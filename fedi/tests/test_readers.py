"""A peer's answer kept to a few is read again as the member it is for.

The servers that serve a post for fewer than everyone serve it to the accounts
it is for, one at a time; so a later copy of it is asked for as the earliest of
ours to follow its author, or the oldest of ours it names. Refused to that
member, it is taken for gone only once it has been refused for a week.
"""

from datetime import timedelta
from unittest.mock import patch
from urllib.parse import urlparse

from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from fedi.audience import AS_PUBLIC
from fedi.models import (
    FediFollowing,
    FediRemoteActivity,
    FediRemoteActor,
    FediRemoteState,
    FediReply,
)
from fedi.services.readers import read_again, reading_again
from fedi.services.refresher import refresh_reply
from notifications.tests.harness import a_member

BOB = "https://peer.example/users/bob"


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class ReadAgainAsTheMemberItIsForTests(TestCase):
    """Dave follows bob, whose post for his followers answers hang under."""

    @classmethod
    def setUpTestData(cls):
        cls.dave = a_member("dave")
        FediRemoteActor.objects.create(id=BOB, username="bob", host="peer.example")
        FediFollowing.objects.create(
            actor=cls.dave.fediactor, remote_actor_id=BOB, state=FediFollowing.ACCEPTED
        )
        cls.post = FediRemoteActivity.objects.create(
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
        # Refused once is not gone: they may have stopped following.
        self.assertIsNone(held.deleted_at)

    def refused_on(self, held, *days, answer=(404, None, None)):
        """Refresh ``held`` on each of ``days`` after now, refused to the member each time."""
        start = timezone.now()
        for day in days:
            with (
                patch("fedi.services.refresher.timezone.now", return_value=start + day),
                patch("fedi.services.refresher._http_get_ap", return_value=answer),
            ):
                refresh_reply(held.ap_id)
        held.refresh_from_db()
        return held

    def test_refused_to_them_for_a_week_three_times_it_is_taken_for_gone(self):
        held = self.refused_on(
            self.held_for_followers(),
            timedelta(0),
            timedelta(days=1),
            timedelta(days=7),
            answer=(403, None, None),
        )

        self.assertIsNotNone(held.deleted_at)

    def test_but_not_three_days_running(self):
        held = self.refused_on(
            self.held_for_followers(), timedelta(0), timedelta(days=1), timedelta(days=2)
        )

        self.assertIsNone(held.deleted_at)

    def test_and_three_refusals_in_an_evening_count_once(self):
        held = self.refused_on(
            self.held_for_followers(),
            timedelta(0),
            timedelta(hours=1),
            timedelta(hours=2),
            timedelta(days=7),
        )

        self.assertIsNone(held.deleted_at)

    def test_and_being_shown_it_again_starts_the_count_afresh(self):
        held = self.held_for_followers()
        self.refused_on(held, timedelta(0), timedelta(days=1))
        shown = (200, {"id": held.ap_id, "content": "<p>Thanks</p>"}, None)
        self.refused_on(held, timedelta(days=2), answer=shown)

        held = self.refused_on(held, timedelta(days=8))

        self.assertIsNone(held.deleted_at)
        self.assertEqual(FediRemoteState.objects.get(ap_id=held.ap_id).refusals, 1)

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
