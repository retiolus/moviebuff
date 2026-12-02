"""A member limited, suspended or frozen by its moderators, as the network sees it."""

import uuid
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch

from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from fedi.audience import AS_PUBLIC
from fedi.circle import circle_on
from fedi.models import (
    FediActivity,
    FediDelivery,
    FediFarewell,
    FediFollower,
    FediFollowing,
    account_block_of,
    forget_account_blocks,
)
from fedi.selectors import FOLLOWING, follow_counts, posts_held
from fedi.services.farewell import say_goodbye
from fedi.services.replies import post_reply
from fedi.tasks import deliver_activity, deliver_farewell, send_to_actor
from lists.services import QUIET, list_create, list_publish, list_update
from movies.models import Movie
from movies.selectors import member_rating, movie_reviews
from movies.tests.factories import corrected, logged
from notifications import services as notify
from notifications.models import Notification
from notifications.selectors import _posts as notified_posts
from notifications.selectors import unread_count
from notifications.tests.harness import AS2, a_member, a_peer, deliver
from users.models import Restriction, UserProfile
from users.selectors import accounts_named
from users.services_restrictions import lift, restrict

AS2_JSON = "application/activity+json"
BOB = "https://peer.example/users/bob"
CAROL_ELSEWHERE = "https://peer.example/users/zoe"
SENT = SimpleNamespace(status_code=202, text="")


def follow(reader, author):
    """Have ``reader`` follow ``author``, both members here, the way a local follow is kept."""
    FediFollowing.objects.create(
        actor=reader.fediactor,
        remote_actor_id=author.fediactor.actor_id,
        state=FediFollowing.ACCEPTED,
    )
    FediFollower.objects.create(
        actor=author.fediactor,
        remote_actor_id=reader.fediactor.actor_id,
        inbox=reader.fediactor.inbox_url,
        state=FediFollower.ACCEPTED,
    )


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class MemberRestrictionTests(TestCase):
    """Alice is kept back; Dave follows her, and so does Bob, elsewhere; Carol does not."""

    @classmethod
    def setUpTestData(cls):
        cls.alice = a_member("alice", display_name="Alice A.", summary="Noir.")
        cls.dave = a_member("dave")
        cls.carol = a_member("carol")
        follow(cls.dave, cls.alice)
        cls.bob = FediFollower.objects.create(
            actor=cls.alice.fediactor,
            remote_actor_id=BOB,
            inbox=f"{BOB}/inbox",
            state=FediFollower.ACCEPTED,
        )
        cls.movie = Movie.objects.create(tmdb_id=1, title="Gladiator")

    def setUp(self):
        self.queued = patch("fedi.tasks.deliver_activity.delay").start()
        self.addCleanup(patch.stopall)

    def kept(self, restriction):
        with self.captureOnCommitCallbacks(execute=True):
            restrict(self.alice, restriction=restriction)

    def let_go(self):
        with self.captureOnCommitCallbacks(execute=True):
            lift(self.alice)

    def post(self, user=None, *, visibility="public"):
        """Write a note filed under #movie, as a member's viewing is, and return its id."""
        actor = (user or self.alice).fediactor
        note_id = f"https://example.com/notes/{uuid.uuid4()}"
        payload = {
            "id": f"https://example.com/activities/{uuid.uuid4()}",
            "type": "Create",
            "actor": actor.actor_id,
            "object": {
                "id": note_id,
                "type": "Note",
                "attributedTo": actor.actor_id,
                "content": "watched",
                "tag": [
                    {"type": "Movie", "name": "Gladiator", "href": "https://example.com/movies/1"},
                    {"type": "Hashtag", "name": "#movie", "href": "https://example.com/tags/movie"},
                ],
            },
        }
        FediActivity.objects.create(
            actor=actor, ap_id=payload["id"], type="Create", payload=payload, visibility=visibility
        )
        return note_id

    def viewing(self, **fields):
        return logged(user=self.alice, movie=self.movie, watched_date=timezone.now(), **fields)

    @staticmethod
    def card(note_id):
        return f'data-item-key="{note_id}"'

    def feed(self, viewer, name, *args):
        self.client.force_login(viewer)
        return self.client.get(reverse(name, args=args))

    def as2(self, path, **extra):
        return self.client.get(path, HTTP_ACCEPT=AS2_JSON, **extra)

    def delivered(self, activity, follower=None):
        """Run the delivery of ``activity`` to ``follower`` and return whether it was posted."""
        follower = follower or self.bob
        delivery, _ = FediDelivery.objects.get_or_create(activity=activity, follower=follower)
        with patch("fedi.tasks.post_activity", return_value=SENT) as posted:
            deliver_activity(activity.id, follower.id, delivery.id)
        return posted.called

    def standing_updates(self):
        return FediActivity.objects.filter(
            actor=self.alice.fediactor, type="Update", payload__object__type="Person"
        ).order_by("created_at", "pk")

    def test_a_limited_member_is_off_strangers_feeds_and_on_their_followers(self):
        note_id = self.post()
        self.kept(Restriction.LIMITED)

        for page in ("local_timeline", "network_timeline"):
            self.assertNotContains(self.feed(self.carol, page), self.card(note_id))
        self.assertNotContains(self.feed(self.carol, "tag_timeline", "movie"), self.card(note_id))
        self.assertContains(self.feed(self.dave, "subscribed_timeline"), self.card(note_id))
        self.assertContains(self.feed(self.alice, "local_timeline"), self.card(note_id))

    def test_a_limited_member_s_public_viewing_goes_out_unlisted_and_is_kept_unlisted(self):
        self.kept(Restriction.LIMITED)

        entry = self.viewing(rating=4.0)
        entry.refresh_from_db()

        note = entry.activity.payload["object"]
        self.assertEqual(note["to"], [self.alice.fediactor.followers_url])
        self.assertEqual(note["cc"], [AS_PUBLIC])
        self.assertEqual(entry.activity.payload["cc"], [AS_PUBLIC])
        self.assertEqual(entry.activity.visibility, "unlisted")
        self.assertEqual(entry.visibility, "public")
        self.assertNotContains(
            self.feed(self.alice, "local_timeline"), self.card(entry.ap_object_id)
        )

    def test_an_edit_under_a_limit_leaves_a_note_where_it_was_published(self):
        before = self.viewing(rating=3.0)
        before.refresh_from_db()
        self.kept(Restriction.LIMITED)
        during = logged(
            user=self.alice,
            movie=Movie.objects.create(tmdb_id=2, title="Heat"),
            watched_date=timezone.now(),
        )
        during.refresh_from_db()

        for entry in (before, during):
            first = entry.activity_id
            corrected(entry, rating=5.0)
            entry.refresh_from_db()
            self.assertEqual(entry.activity_id, first)
            self.assertEqual(entry.activity.type, "Update")
        self.assertEqual(before.activity.visibility, "public")
        self.assertEqual(during.activity.visibility, "unlisted")
        self.assertFalse(FediActivity.objects.filter(type="Delete").exists())

    def test_a_limit_whose_time_has_passed_is_not_kept_before_the_sweep_clears_it(self):
        with self.captureOnCommitCallbacks(execute=True):
            restrict(
                self.alice,
                restriction=Restriction.LIMITED,
                ends_at=timezone.now() + timedelta(days=1),
            )
        self.assertEqual(account_block_of(self.alice.fediactor.actor_id), "limit")
        UserProfile.objects.filter(user=self.alice).update(
            restriction_ends_at=timezone.now() - timedelta(minutes=1)
        )
        forget_account_blocks()

        self.assertIsNone(account_block_of(self.alice.fediactor.actor_id))
        entry = self.viewing(rating=4.0)
        entry.refresh_from_db()
        self.assertEqual(entry.activity.visibility, "public")
        self.assertContains(self.feed(self.carol, "local_timeline"), self.card(entry.ap_object_id))

    def test_an_edit_after_the_limit_is_lifted_leaves_a_note_where_it_was_published(self):
        self.kept(Restriction.LIMITED)
        entry = self.viewing(rating=3.0)
        entry.refresh_from_db()
        first = entry.activity_id
        self.let_go()

        corrected(entry, rating=5.0)
        entry.refresh_from_db()

        self.assertEqual(entry.activity_id, first)
        self.assertEqual(entry.activity.type, "Update")
        self.assertEqual(entry.activity.visibility, "unlisted")
        self.assertFalse(FediActivity.objects.filter(type="Delete").exists())

    def test_an_entry_widened_by_its_author_is_still_published_anew(self):
        entry = self.viewing(rating=3.0, visibility="unlisted")
        entry.refresh_from_db()
        first = entry.activity_id

        corrected(entry, visibility="public")
        entry.refresh_from_db()

        self.assertNotEqual(entry.activity_id, first)
        self.assertEqual(entry.activity.visibility, "public")
        self.assertEqual(FediActivity.objects.get(pk=first).type, "Delete")

    def test_a_list_published_under_a_limit_is_edited_in_place_once_it_is_lifted(self):
        self.kept(Restriction.LIMITED)
        lst = list_create(
            owner=self.alice,
            title="Epics",
            visibility="public",
            first_work=self.movie,
            by=self.alice,
        )
        lst.refresh_from_db()
        list_publish(list_id=lst.pk, now=lst.updated_at + QUIET)
        lst.refresh_from_db()
        first = lst.activity_id
        self.assertEqual(lst.activity.visibility, "unlisted")
        self.let_go()

        list_update(lst=lst, title="Swords and sandals", description="")
        lst.refresh_from_db()
        list_publish(list_id=lst.pk, now=lst.updated_at + QUIET)
        lst.refresh_from_db()

        self.assertEqual(lst.activity_id, first)
        self.assertEqual(lst.activity.type, "Update")
        self.assertFalse(FediActivity.objects.filter(type="Delete").exists())

    def test_a_limited_member_s_public_answer_goes_out_unlisted(self):
        note_id = self.post(self.dave)
        self.kept(Restriction.LIMITED)

        with patch("fedi.tasks.send_to_actor.delay"):
            reply = post_reply(self.alice.fediactor, note_id, "Agreed.", visibility="public")

        published = FediActivity.objects.get(payload__object__id=reply.ap_id)
        self.assertEqual(published.visibility, "unlisted")
        self.assertNotIn(AS_PUBLIC, published.payload["to"])
        self.assertIn(AS_PUBLIC, published.payload["cc"])

    def test_a_suspended_member_s_actor_is_served_short_saying_so(self):
        self.kept(Restriction.SUSPENDED)

        document = self.as2(reverse("actor", args=["alice"])).json()

        self.assertIs(document["suspended"], True)
        self.assertEqual(
            set(document) - {"@context"},
            {
                "id",
                "type",
                "preferredUsername",
                "inbox",
                "outbox",
                "followers",
                "following",
                "publicKey",
                "suspended",
            },
        )
        self.assertEqual(document["@context"][2]["suspended"], "toot:suspended")
        self.assertTrue(document["publicKey"]["publicKeyPem"])

    def test_a_suspended_or_leaving_member_s_documents_are_refused_and_closed_ones_missing(self):
        note_id = self.post()
        activity_id = FediActivity.objects.get(payload__object__id=note_id).ap_id
        closed_id = self.post(visibility="followers")
        lst = list_create(
            owner=self.alice,
            title="Epics",
            visibility="public",
            first_work=self.movie,
            by=self.alice,
        )
        for restriction in (Restriction.SUSPENDED, Restriction.LEAVING):
            with self.subTest(restriction=restriction):
                self.kept(restriction)
                for path in (
                    reverse("outbox", args=["alice"]),
                    reverse("followers", args=["alice"]),
                    reverse("following", args=["alice"]),
                    reverse("shelf", args=["alice", "complete"]),
                    reverse("list_detail", args=[lst.pk]),
                    note_id.removeprefix("https://example.com"),
                    activity_id.removeprefix("https://example.com"),
                ):
                    self.assertEqual(self.as2(path).status_code, 403, path)
                self.assertEqual(
                    self.as2(closed_id.removeprefix("https://example.com")).status_code, 404
                )
                self.client.force_login(self.carol)
                for page in (note_id, f"https://example.com{reverse('outbox', args=['alice'])}"):
                    self.assertEqual(
                        self.client.get(page.removeprefix("https://example.com")).status_code, 404
                    )
                self.client.logout()
                # Unless they never federated: nothing then says they exist.
                profile = self.alice.userprofile
                profile.fedi_enabled = False
                profile.save(update_fields=["fedi_enabled"])
                for path in (
                    reverse("outbox", args=["alice"]),
                    reverse("followers", args=["alice"]),
                ):
                    self.assertEqual(self.as2(path).status_code, 404, path)
                profile.fedi_enabled = True
                profile.save(update_fields=["fedi_enabled"])
                # Still found: a peer asking who the account is learns it is suspended.
                finger = self.client.get(
                    reverse("webfinger"), {"resource": "acct:alice@example.com"}
                )
                self.assertEqual(finger.status_code, 200)

    def test_a_suspended_member_s_profile_is_missing_to_everybody_else(self):
        self.kept(Restriction.SUSPENDED)

        for viewer in (self.carol, self.dave):
            self.client.force_login(viewer)
            self.assertEqual(self.client.get(reverse("actor", args=["alice"])).status_code, 404)
            self.assertEqual(
                self.client.get(reverse("user_profile_legacy", args=["alice"])).status_code, 404
            )
            self.assertEqual(self.client.get(reverse("followers", args=["alice"])).status_code, 404)

    def test_a_suspended_member_is_read_nowhere_here(self):
        note_id = self.post()
        self.viewing(rating=5.0, review="Strength and honour.")
        notify.followed(self.carol, notify.local_brief(self.alice))
        self.assertEqual(unread_count(self.carol), 1)
        self.kept(Restriction.SUSPENDED)

        self.assertNotContains(self.feed(self.dave, "subscribed_timeline"), self.card(note_id))
        self.assertNotContains(self.feed(self.carol, "local_timeline"), self.card(note_id))
        self.assertFalse(movie_reviews(self.movie, viewer=self.dave).exists())
        self.assertEqual(member_rating(self.movie), (None, 0))
        self.assertEqual(unread_count(self.carol), 0)
        self.assertEqual(accounts_named("alice"), [])
        self.client.force_login(self.carol)
        found = self.client.get(reverse("search"), {"q": "@alice"})
        self.assertNotContains(found, "@alice@example.com")

    def test_the_accounts_a_reader_follows_leave_a_suspended_member_out(self):
        self.viewing(rating=5.0, review="Strength and honour.")
        self.assertTrue(circle_on(self.movie, self.dave))

        self.kept(Restriction.SUSPENDED)

        self.assertEqual(circle_on(self.movie, self.dave), [])

    def test_a_suspended_member_s_post_is_drawn_nowhere_a_peer_s_points_at_it(self):
        note_id = self.post()
        self.assertIn(note_id, posts_held([note_id], reader=None))
        self.assertIn(note_id, notified_posts([note_id], reader=self.dave))

        self.kept(Restriction.SUSPENDED)

        for reader in (None, self.dave, self.carol):
            self.assertEqual(posts_held([note_id], reader=reader), {})
            self.assertEqual(notified_posts([note_id], reader=reader), {})

    def test_a_suspended_member_is_on_nobody_s_follow_pages_or_counts(self):
        self.assertEqual(follow_counts(self.dave.fediactor)[FOLLOWING], 1)

        self.kept(Restriction.SUSPENDED)

        self.assertEqual(follow_counts(self.dave.fediactor)[FOLLOWING], 0)
        for viewer in (self.carol, self.dave):
            page = self.feed(viewer, "following", "dave")
            self.assertEqual(page.status_code, 200)
            self.assertNotContains(page, "Alice A.")

    def test_suspending_and_lifting_each_send_the_account_s_document_to_its_followers(self):
        self.kept(Restriction.SUSPENDED)
        suspended = self.standing_updates().get()
        self.assertIs(suspended.payload["object"]["suspended"], True)
        self.assertNotIn("name", suspended.payload["object"])
        self.assertTrue(self.delivered(suspended))

        self.let_go()
        whole = self.standing_updates().last()
        self.assertNotEqual(whole, suspended)
        self.assertNotIn("suspended", whole.payload["object"])
        self.assertEqual(whole.payload["object"]["name"], "Alice A.")
        self.assertTrue(self.delivered(whole))
        self.assertFalse(self.delivered(suspended))

    def test_nothing_else_of_a_suspended_member_s_leaves_but_what_takes_something_back(self):
        post = FediActivity.objects.get(payload__object__id=self.post())
        self.kept(Restriction.SUSPENDED)

        self.assertFalse(self.delivered(post))
        delivery = FediDelivery.objects.get(activity=post, follower=self.bob)
        self.assertEqual(
            (delivery.status, delivery.last_error),
            (FediDelivery.FAILED, "Its author is suspended"),
        )
        withdrawal = FediActivity.objects.create(
            actor=self.alice.fediactor,
            ap_id=f"https://example.com/activities/{uuid.uuid4()}",
            type="Delete",
            payload={"type": "Delete", "object": "https://example.com/notes/1"},
        )
        self.assertTrue(self.delivered(withdrawal))
        with (
            patch("fedi.tasks.fetch_actor", return_value=a_peer(CAROL_ELSEWHERE)),
            patch("fedi.tasks.post_activity", return_value=SENT) as posted,
        ):
            send_to_actor(self.alice.fediactor.id, CAROL_ELSEWHERE, {"type": "Like"})
            self.assertFalse(posted.called)
            send_to_actor(self.alice.fediactor.id, CAROL_ELSEWHERE, {"type": "Undo"})
            self.assertTrue(posted.called)

    def test_the_farewell_of_a_suspended_member_is_still_signed_and_sent(self):
        self.kept(Restriction.SUSPENDED)

        self.assertGreaterEqual(say_goodbye(self.alice), 1)
        farewell = FediFarewell.objects.get(inbox=f"{BOB}/inbox")
        with patch("fedi.tasks.post_as_it_was_signed", return_value=SENT) as posted:
            deliver_farewell(farewell.id)
        self.assertEqual(posted.call_args.args[0], f"{BOB}/inbox")

    def test_a_new_follow_of_a_suspended_member_is_refused_and_a_standing_one_kept(self):
        self.kept(Restriction.SUSPENDED)
        zoe = a_peer(CAROL_ELSEWHERE, username="zoe")

        for document, follow_id in ((zoe, "zoe/follows/1"), (a_peer(BOB), "bob/follows/2")):
            with patch("fedi.tasks.fetch_actor", return_value=document):
                deliver(
                    {
                        "@context": [AS2],
                        "id": f"https://peer.example/{follow_id}",
                        "type": "Follow",
                        "actor": document["id"],
                        "object": self.alice.fediactor.actor_id,
                    },
                    to="alice",
                    signed_by=document,
                )

        refused = FediFollower.objects.get(remote_actor_id=CAROL_ELSEWHERE)
        self.assertEqual(refused.state, FediFollower.BLOCKED)
        reject = FediActivity.objects.get(type="Reject")
        self.assertEqual(reject.payload["object"]["id"], "https://peer.example/zoe/follows/1")
        self.assertTrue(self.delivered(reject, refused))
        self.bob.refresh_from_db()
        self.assertEqual(self.bob.state, FediFollower.ACCEPTED)
        self.assertEqual(FediActivity.objects.filter(type__in=["Accept", "Reject"]).count(), 1)
        self.assertFalse(Notification.objects.filter(recipient=self.alice).exists())

    def test_what_is_sent_to_a_suspended_member_raises_nothing(self):
        note_id = self.post()
        self.kept(Restriction.SUSPENDED)
        bob = a_peer(BOB)

        for kind, obj in (("Like", note_id), ("Announce", note_id)):
            deliver(
                {
                    "@context": [AS2],
                    "id": f"https://peer.example/{kind.lower()}s/1",
                    "type": kind,
                    "actor": BOB,
                    "object": obj,
                    "to": [AS_PUBLIC],
                },
                to="alice",
                signed_by=bob,
            )

        self.assertFalse(Notification.objects.filter(recipient=self.alice).exists())

    def test_a_frozen_member_is_unchanged_on_the_wire(self):
        post = FediActivity.objects.get(payload__object__id=self.post())
        self.kept(Restriction.FROZEN)

        self.assertFalse(self.standing_updates().exists())
        document = self.as2(reverse("actor", args=["alice"])).json()
        self.assertNotIn("suspended", document)
        self.assertEqual(document["name"], "Alice A.")
        self.assertEqual(self.as2(reverse("outbox", args=["alice"])).status_code, 200)
        self.assertTrue(self.delivered(post))
        entry = self.viewing()
        entry.refresh_from_db()
        self.assertEqual(entry.activity.visibility, "public")
        self.assertContains(self.feed(self.carol, "local_timeline"), self.card(post.object_id))
