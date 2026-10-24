"""A mark is read, and sent, only as far as its author chose.

Four degrees, the ones Mastodon writes on the wire: public, unlisted, followers
and direct — a mark names nobody, so a direct one is its author's alone. The
note a mark publishes is addressed that way, delivered that way, served that
way, and every page that shows the mark to somebody else asks it first. A mark
whose visibility moves has its note withdrawn and published anew.
"""

from unittest.mock import patch
from urllib.parse import urlparse

from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from fedi.audience import AS_PUBLIC, ONLY_ME, addressed_as, narrower, shown_as, up_to, widest
from fedi.circle import circle_on
from fedi.models import (
    FediActivity,
    FediFollower,
    FediFollowing,
    FediRemoteActivity,
    FediRemoteActor,
    FediRemoteState,
    FediReply,
)
from fedi.selectors import reactions_for
from fedi.services.readers import read_again, reading_again
from fedi.services.refresher import refresh_reply
from fedi.services.replies import post_reply, withdraw_reply
from fedi.services.standings import publish_removal, shelf_items
from fedi.utils import enqueue_fanout
from moviebuff.visibility import FOR_A_FOLLOWER, sayable_in
from movies.models import Movie, Watched, Watchlist
from movies.selectors import member_rating, movie_reviews
from notifications.tests.harness import a_member

FOLLOWERS = "https://example.com/users/alice/followers"
BOB = "https://peer.example/users/bob"


class AddressedAsTests(SimpleTestCase):
    def test_the_four_degrees_are_written_the_way_mastodon_writes_them(self):
        self.assertEqual(
            addressed_as("public", FOLLOWERS, [BOB]), {"to": [AS_PUBLIC], "cc": [FOLLOWERS, BOB]}
        )
        self.assertEqual(
            addressed_as("unlisted", FOLLOWERS, [BOB]), {"to": [FOLLOWERS], "cc": [AS_PUBLIC, BOB]}
        )
        self.assertEqual(
            addressed_as("followers", FOLLOWERS, [BOB]), {"to": [FOLLOWERS], "cc": [BOB]}
        )
        self.assertEqual(addressed_as("direct", FOLLOWERS, [BOB]), {"to": [BOB], "cc": []})

    def test_a_direct_mark_naming_nobody_is_addressed_to_nobody(self):
        self.assertEqual(addressed_as("direct", FOLLOWERS), {"to": [], "cc": []})

    def test_the_degrees_are_ordered_from_the_widest(self):
        self.assertEqual(narrower("public", "followers"), "followers")
        self.assertEqual(narrower("unlisted", "public"), "unlisted")
        self.assertEqual(narrower("deleted", "public"), "deleted")
        self.assertEqual(up_to("followers"), ("followers", "direct"))
        self.assertEqual(widest(["direct", "followers"]), "followers")
        self.assertEqual(widest([]), "direct")

    def test_a_note_speaks_only_of_marks_everyone_it_reaches_may_read(self):
        self.assertEqual(sayable_in("public"), ("public", "unlisted"))
        self.assertEqual(sayable_in("unlisted"), ("public", "unlisted"))
        self.assertEqual(sayable_in("followers"), FOR_A_FOLLOWER)
        self.assertIn("direct", sayable_in("direct"))

    def test_a_mark_naming_nobody_is_labelled_as_its_author_s_alone(self):
        self.assertEqual(shown_as("direct", {"to": [], "cc": []}, ours=True), ONLY_ME)
        mine = "https://example.com/users/alice"
        self.assertEqual(
            shown_as("direct", {"attributedTo": mine, "to": [mine]}, ours=True), ONLY_ME
        )
        self.assertEqual(shown_as("direct", {"to": [BOB], "cc": []}, ours=True), "direct")
        self.assertEqual(shown_as("followers", {"to": [FOLLOWERS]}, ours=True), "followers")

    def test_a_peer_s_message_delivered_blind_is_not_labelled_as_a_note_to_self(self):
        self.assertEqual(shown_as("direct", {"attributedTo": BOB}, ours=False), "direct")


def follow(reader, author):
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
class AMarkKeptToAFewTests(TestCase):
    """Alice marks films; Dave follows her; Carol does not."""

    def setUp(self):
        self.alice = a_member("alice")
        self.dave = a_member("dave")
        self.carol = a_member("carol")
        follow(self.dave, self.alice)
        self.movie = Movie.objects.create(tmdb_id=1, title="Gladiator")
        delivery = patch("fedi.tasks.deliver_activity.delay")
        delivery.start()
        self.addCleanup(delivery.stop)

    def viewing(self, visibility, **extra):
        return Watched.objects.create(
            user=self.alice,
            movie=self.movie,
            watched_date=timezone.now(),
            visibility=visibility,
            **extra,
        )

    def note_of(self, entry):
        entry.refresh_from_db()
        return entry.activity.payload["object"]

    def test_a_viewing_for_followers_is_addressed_to_them(self):
        note = self.note_of(self.viewing("followers"))

        self.assertEqual(note["to"], [self.alice.fediactor.followers_url])
        self.assertNotIn(AS_PUBLIC, [*note["to"], *note["cc"]])

    def test_an_unlisted_one_names_the_public_in_cc(self):
        note = self.note_of(self.viewing("unlisted"))

        self.assertEqual(note["cc"], [AS_PUBLIC])

    def test_one_kept_to_its_author_goes_to_nobody(self):
        entry = self.viewing("direct")
        entry.refresh_from_db()

        self.assertEqual(entry.activity.payload["to"], [])
        self.assertEqual(enqueue_fanout(entry.activity), 0)

    def test_moving_its_visibility_withdraws_the_note_and_publishes_a_new_one(self):
        entry = self.viewing("public")
        entry.refresh_from_db()
        first, first_note = entry.activity, entry.ap_object_id

        entry.visibility = "followers"
        entry.save()

        first.refresh_from_db()
        entry.refresh_from_db()
        self.assertEqual(first.type, "Delete")
        self.assertEqual(first.payload["to"], [AS_PUBLIC])
        self.assertNotEqual(entry.ap_object_id, first_note)
        self.assertEqual(entry.activity.type, "Create")
        self.assertEqual(entry.activity.visibility, "followers")

    def test_withdrawing_a_viewing_for_followers_tells_only_them(self):
        entry = self.viewing("followers")
        entry.refresh_from_db()
        activity = entry.activity

        entry.delete()

        activity.refresh_from_db()
        self.assertEqual(activity.type, "Delete")
        self.assertEqual(activity.payload["to"], [self.alice.fediactor.followers_url])

    def test_a_shelf_left_by_a_mark_kept_to_its_author_is_said_to_nobody(self):
        self.assertIsNone(
            publish_removal(
                self.alice, item_url="https://x", wire_state="complete", visibility="direct"
            )
        )

    def shelf(self, viewer=None):
        if viewer:
            self.client.force_login(viewer)
        return self.client.get(reverse("actor", args=["alice"]) + "?tab=watched&view=posters")

    def test_a_follower_sees_a_viewing_for_followers_on_the_shelf(self):
        self.viewing("followers")

        self.assertContains(self.shelf(self.dave), "Gladiator")

    def test_a_stranger_does_not(self):
        self.viewing("followers")

        self.assertNotContains(self.shelf(self.carol), "Gladiator")
        self.client.logout()
        self.assertNotContains(self.shelf(), "Gladiator")

    def test_a_viewing_kept_to_its_author_is_on_their_own_shelf_alone(self):
        self.viewing("direct")

        self.assertContains(self.shelf(self.alice), "Gladiator")
        self.assertNotContains(self.shelf(self.dave), "Gladiator")

    def test_a_film_added_to_the_watchlist_takes_the_default_and_shows_only_to_its_readers(self):
        profile = self.alice.userprofile
        profile.default_visibility = "followers"
        profile.save()
        self.client.force_login(self.alice)

        self.client.post(reverse("add_watchlist", args=[self.movie.id]))
        watchlist = reverse("actor", args=["alice"]) + "?tab=watchlist&view=posters"

        self.assertEqual(Watchlist.objects.get().visibility, "followers")
        self.client.force_login(self.dave)
        self.assertContains(self.client.get(watchlist), "Gladiator")
        self.client.force_login(self.carol)
        self.assertNotContains(self.client.get(watchlist), "Gladiator")

    def test_a_title_s_average_counts_only_what_anyone_may_read(self):
        self.viewing("followers", rating=1.0)
        Watched.objects.create(
            user=self.carol,
            movie=self.movie,
            watched_date=timezone.now(),
            rating=5.0,
            visibility="public",
        )

        self.assertEqual(member_rating(self.movie), (5.0, 1))

    def test_a_review_for_followers_is_listed_for_a_follower_alone(self):
        self.viewing("followers", review="Too long.")

        self.assertEqual(movie_reviews(self.movie, viewer=self.dave).count(), 1)
        self.assertEqual(movie_reviews(self.movie, viewer=self.carol).count(), 0)
        self.assertEqual(movie_reviews(self.movie, viewer=None).count(), 0)

    def test_the_block_of_accounts_followed_leaves_out_a_mark_kept_to_its_author(self):
        self.viewing("direct", rating=4.0)

        self.assertEqual(circle_on(self.movie, self.dave), [])

    def test_the_shelf_collection_lists_only_what_anyone_may_read(self):
        self.viewing("followers")

        self.assertEqual(shelf_items(self.alice, "watched"), [])

    def note_page(self, entry, viewer=None, **headers):
        entry.refresh_from_db()
        if viewer:
            self.client.force_login(viewer)
        return self.client.get(reverse("note_object", args=[entry.fedi_review_uuid]), **headers)

    def test_a_note_for_followers_opens_for_a_follower(self):
        page = self.note_page(self.viewing("followers"), self.dave)

        self.assertEqual(page.status_code, 200)
        self.assertEqual(page["X-Robots-Tag"], "noindex")

    def test_and_answers_nobody_else(self):
        entry = self.viewing("followers")

        self.assertEqual(self.note_page(entry, self.carol).status_code, 404)
        self.client.logout()
        self.assertEqual(self.note_page(entry).status_code, 404)

    def test_nor_any_server_asking_without_a_signature(self):
        page = self.note_page(
            self.viewing("followers"), self.dave, HTTP_ACCEPT="application/activity+json"
        )

        self.assertEqual(page.status_code, 404)

    def test_the_outbox_holds_what_is_unlisted_and_never_what_is_kept_to_one(self):
        unlisted = self.viewing("unlisted")
        kept = Watched.objects.create(
            user=self.alice,
            movie=Movie.objects.create(tmdb_id=2, title="Heat"),
            watched_date=timezone.now(),
            visibility="direct",
        )
        unlisted.refresh_from_db()
        kept.refresh_from_db()

        outbox = self.client.get(
            reverse("outbox", args=["alice"]) + "?page=1",
            HTTP_ACCEPT="application/activity+json",
        ).json()

        ids = [item["object"]["id"] for item in outbox["orderedItems"]]
        self.assertIn(unlisted.ap_object_id, ids)
        self.assertNotIn(kept.ap_object_id, ids)

    def test_a_post_kept_to_a_few_takes_no_boost_from_here(self):
        entry = self.viewing("followers")
        entry.refresh_from_db()

        tally = reactions_for([entry.ap_object_id], self.dave.fediactor)[entry.ap_object_id]

        self.assertFalse(tally["open_to_all"])

    def test_one_tap_takes_the_account_s_default(self):
        profile = self.alice.userprofile
        profile.default_visibility = "followers"
        profile.save()
        self.client.force_login(self.alice)

        self.client.post(reverse("add_watched", args=[self.movie.id]))

        self.assertEqual(Watched.objects.get().visibility, "followers")

    def test_the_default_is_set_in_privacy(self):
        self.client.force_login(self.alice)

        self.client.post(reverse("settings"), {"tab": "privacy", "default_visibility": "unlisted"})

        self.alice.userprofile.refresh_from_db()
        self.assertEqual(self.alice.userprofile.default_visibility, "unlisted")

    def test_a_default_that_is_not_a_degree_is_refused_and_the_old_one_kept(self):
        self.client.force_login(self.alice)

        page = self.client.post(
            reverse("settings"), {"tab": "privacy", "default_visibility": "friends"}, follow=True
        )

        self.alice.userprofile.refresh_from_db()
        self.assertEqual(self.alice.userprofile.default_visibility, "public")
        self.assertContains(page, "Select a valid choice.")

    def test_the_log_form_says_who_it_is_for(self):
        self.client.force_login(self.alice)

        self.client.post(
            reverse("add_to_watched", args=[self.movie.id]),
            {"watched_date": "2026-10-20", "rating": "4.0", "visibility": "followers"},
        )

        self.assertEqual(Watched.objects.get().visibility, "followers")


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class AnAnswerReachesNoWiderTests(TestCase):
    def setUp(self):
        self.dave = a_member("dave")

        FediRemoteActor.objects.create(id=BOB, username="bob", host="peer.example")
        FediFollowing.objects.create(
            actor=self.dave.fediactor, remote_actor_id=BOB, state=FediFollowing.ACCEPTED
        )
        self.post = FediRemoteActivity.objects.create(
            remote_actor_id=BOB,
            ap_id=f"{BOB}/act/1",
            type="Create",
            payload={
                "id": f"{BOB}/act/1",
                "type": "Create",
                "actor": BOB,
                "object": {
                    "id": f"{BOB}/notes/1",
                    "type": "Note",
                    "attributedTo": BOB,
                    "content": "for my followers",
                    "to": [f"{BOB}/followers"],
                },
            },
        )
        sending = patch("fedi.tasks.send_to_actor.delay")
        self.sent = sending.start()
        self.addCleanup(sending.stop)

    def test_a_post_for_followers_is_answered_for_followers_at_most(self):
        tally = reactions_for([self.post.object_id], self.dave.fediactor)[self.post.object_id]

        self.assertEqual([value for value, _ in tally["reply_choices"]], ["followers", "direct"])
        self.assertEqual(tally["reply_default"], "followers")

    def test_one_for_followers_is_sent(self):
        reply = post_reply(self.dave.fediactor, self.post.object_id, "Same!")

        self.assertEqual(reply.audience, "followers")
        published = FediActivity.objects.get(type="Create")
        self.assertEqual(published.visibility, "followers")
        self.assertEqual(published.payload["cc"], [BOB])

    def test_one_left_unsaid_starts_as_wide_as_the_post_whatever_the_marks_default(self):
        profile = self.dave.userprofile
        profile.default_visibility = "direct"
        profile.save()
        open_post = FediRemoteActivity.objects.create(
            remote_actor_id=BOB,
            ap_id=f"{BOB}/act/2",
            type="Create",
            payload={
                "id": f"{BOB}/act/2",
                "type": "Create",
                "actor": BOB,
                "object": {
                    "id": f"{BOB}/notes/2",
                    "type": "Note",
                    "attributedTo": BOB,
                    "content": "for everyone",
                    "to": [AS_PUBLIC],
                },
            },
        )

        tally = reactions_for([open_post.object_id], self.dave.fediactor)[open_post.object_id]

        self.assertEqual(tally["reply_default"], "public")
        self.assertEqual(
            post_reply(self.dave.fediactor, open_post.object_id, "Yes").audience, "public"
        )

    def test_a_direct_one_goes_to_whoever_it_names_though_they_follow_us(self):
        FediFollower.objects.create(
            actor=self.dave.fediactor,
            remote_actor_id=BOB,
            inbox=f"{BOB}/inbox",
            state=FediFollower.ACCEPTED,
        )

        post_reply(self.dave.fediactor, self.post.object_id, "Psst", visibility="direct")

        published = FediActivity.objects.get(type="Create")
        self.assertEqual(published.payload["to"], [BOB])
        self.assertEqual(self.sent.call_args.args[1], BOB)

    def test_one_of_ours_kept_to_a_few_is_never_fetched_back_and_taken_for_gone(self):
        reply = post_reply(self.dave.fediactor, self.post.object_id, "Same!")

        with patch("fedi.services.refresher._http_get_ap") as fetch:
            refresh_reply(reply.ap_id)

        fetch.assert_not_called()
        reply.refresh_from_db()
        self.assertIsNone(reply.deleted_at)

    def test_showing_the_thread_schedules_no_fetch_of_it(self):
        reply = post_reply(self.dave.fediactor, self.post.object_id, "Same!")
        self.client.force_login(self.dave)

        # The sweep left to run later, as it does outside tests.
        with patch("fedi.swr._sweep_soon"):
            page = self.client.get(reverse("remote_note", args=[self.post.id]))

        self.assertContains(page, "Same!")
        self.assertFalse(FediRemoteState.objects.filter(ap_id=reply.ap_id).exists())

    def held_for_followers(self, author=BOB):
        held = FediReply.objects.create(
            parent_note_id=self.post.object_id,
            ap_id=f"{author}/notes/2",
            author_actor_id=author,
            content_html="<p>Thanks</p>",
            published=timezone.now(),
            raw={"id": f"{author}/notes/2", "to": [f"{author}/followers"]},
        )
        FediRemoteState.objects.create(
            ap_id=held.ap_id, kind=FediRemoteState.REPLY, host=urlparse(author).hostname
        )
        return held

    def test_nor_is_a_peer_s_one_that_none_of_ours_may_read(self):
        held = self.held_for_followers("https://other.example/users/erin")

        with patch("fedi.services.refresher._http_get_ap") as fetch:
            refresh_reply(held.ap_id)

        fetch.assert_not_called()
        held.refresh_from_db()
        self.assertIsNone(held.deleted_at)
        self.assertFalse(FediRemoteState.objects.filter(ap_id=held.ap_id).exists())

    def test_one_for_followers_is_read_again_as_the_member_who_follows_its_author(self):
        held = self.held_for_followers()

        with patch("fedi.services.refresher._http_get_ap", return_value=(404, None, None)) as fetch:
            refresh_reply(held.ap_id)

        self.assertEqual(fetch.call_args.kwargs["signer"], self.dave.fediactor)
        held.refresh_from_db()
        # Refused to them is not gone: they may have stopped following.
        self.assertIsNone(held.deleted_at)

    def test_but_not_as_a_member_still_waiting_to_be_accepted(self):
        FediFollowing.objects.filter(actor=self.dave.fediactor).update(state=FediFollowing.PENDING)

        self.assertEqual(reading_again(self.held_for_followers()), (False, None))

    def test_showing_the_thread_schedules_reading_it_again_as_them(self):
        held = self.held_for_followers()
        FediRemoteState.objects.all().delete()
        self.client.force_login(self.dave)

        with patch("fedi.swr._sweep_soon"):
            self.client.get(reverse("remote_note", args=[self.post.id]))

        self.assertTrue(FediRemoteState.objects.filter(ap_id=held.ap_id).exists())

    def test_a_thread_is_asked_all_at_once_and_answered_as_one_at_a_time_would_be(self):
        kept = [
            self.held_for_followers(),
            self.held_for_followers("https://other.example/users/erin"),
            FediReply.objects.create(
                parent_note_id=self.post.object_id,
                ap_id=f"{BOB}/notes/5",
                author_actor_id=BOB,
                content_html="<p>Psst</p>",
                published=timezone.now(),
                raw={"id": f"{BOB}/notes/5", "to": [self.dave.fediactor.actor_id]},
            ),
            FediReply.objects.create(
                parent_note_id=self.post.object_id,
                ap_id=f"{BOB}/notes/6",
                author_actor_id=BOB,
                content_html="<p>Hi</p>",
                published=timezone.now(),
                raw={"id": f"{BOB}/notes/6", "to": [AS_PUBLIC]},
            ),
        ]

        pat = "https://pending.example/users/pat"
        FediFollowing.objects.create(
            actor=self.dave.fediactor, remote_actor_id=pat, state=FediFollowing.PENDING
        )
        kept.append(self.held_for_followers(pat))
        kept.append(
            FediReply.objects.create(
                parent_note_id=self.post.object_id,
                ap_id="https://mirror.example/notes/7",
                author_actor_id=BOB,
                content_html="<p>Elsewhere</p>",
                published=timezone.now(),
                raw={"id": "https://mirror.example/notes/7", "to": [f"{BOB}/followers"]},
            )
        )

        with self.assertNumQueries(2):
            again = read_again(kept)

        self.assertEqual(again, {r.ap_id for r in kept if reading_again(r)[0]})
        self.assertEqual(len(again), 3)

    def test_but_one_its_server_says_is_gone_is_gone(self):
        held = self.held_for_followers()

        with patch("fedi.services.refresher._http_get_ap", return_value=(410, None, None)):
            refresh_reply(held.ap_id)

        held.refresh_from_db()
        self.assertIsNotNone(held.deleted_at)

    def test_and_one_kept_to_a_member_is_read_as_them_alone(self):
        named = FediReply.objects.create(
            parent_note_id=self.post.object_id,
            ap_id=f"{BOB}/notes/3",
            author_actor_id=BOB,
            content_html="<p>Psst</p>",
            published=timezone.now(),
            raw={"id": f"{BOB}/notes/3", "to": [self.dave.fediactor.actor_id]},
        )
        elsewhere = FediReply.objects.create(
            parent_note_id=self.post.object_id,
            ap_id="https://mirror.example/notes/4",
            author_actor_id=BOB,
            content_html="<p>Psst</p>",
            published=timezone.now(),
            raw={"id": "https://mirror.example/notes/4", "to": [self.dave.fediactor.actor_id]},
        )

        self.assertEqual(reading_again(named), (True, self.dave.fediactor))
        self.assertEqual(reading_again(elsewhere), (False, None))

    def test_one_already_marked_gone_while_still_served_can_still_be_taken_back(self):
        reply = post_reply(self.dave.fediactor, self.post.object_id, "Same!")
        FediReply.objects.filter(pk=reply.pk).update(deleted_at=timezone.now())
        reply.refresh_from_db()
        self.sent.reset_mock()

        self.assertTrue(withdraw_reply(self.dave.fediactor, reply))

        notice = FediActivity.objects.get(type="Delete")
        self.assertIn(BOB, notice.payload["cc"])
        self.assertEqual({call.args[1] for call in self.sent.call_args_list}, {BOB})
        self.assertFalse(
            FediActivity.objects.filter(type="Create", deleted_at__isnull=True).exists()
        )

    def test_a_note_to_self_under_one_s_own_post_is_kept_to_its_author(self):
        viewing = Watched.objects.create(
            user=self.dave,
            movie=Movie.objects.create(tmdb_id=3, title="Ran"),
            watched_date=timezone.now(),
        )
        viewing.refresh_from_db()

        reply = post_reply(
            self.dave.fediactor, viewing.ap_object_id, "Rewatch in spring", visibility="direct"
        )

        self.assertEqual(reply.audience, "direct")
        self.assertFalse(FediReply.objects.readable_by(None).filter(pk=reply.pk).exists())
        self.assertTrue(
            FediReply.objects.readable_by(self.dave.fediactor).filter(pk=reply.pk).exists()
        )

    def test_taking_a_direct_one_back_from_its_page_tells_whoever_it_named(self):
        reply = post_reply(self.dave.fediactor, self.post.object_id, "Psst", visibility="direct")
        self.sent.reset_mock()
        self.client.force_login(self.dave)

        self.client.post(reverse("delete_activity", args=["dave"]), {"note_id": reply.ap_id})

        reply.refresh_from_db()
        self.assertIsNotNone(reply.deleted_at)
        notice = FediActivity.objects.get(type="Delete")
        self.assertEqual(notice.payload["to"], [BOB])
        self.assertEqual({call.args[1] for call in self.sent.call_args_list}, {BOB})
