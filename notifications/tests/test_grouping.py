"""Thirty people doing the same thing is one line, and the window that says so."""

from datetime import timedelta

from django.test import SimpleTestCase, TestCase, override_settings
from django.utils import timezone

from notifications.models import Notification
from notifications.selectors import group_stream, lines_for, unread_count, who_did_it
from notifications.services import GROUP_WINDOW, followed, reacted, remote_brief

from .harness import a_member, a_peer, a_post

BOB = "https://peer.example/users/bob"
CAROL = "https://third.example/users/carol"


@override_settings(ACTIVITYPUB_ENABLED=True, ACTIVITYPUB_DOMAIN="https://example.com")
class GroupingTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.alice = a_member("alice")
        cls.note = a_post(cls.alice)

    def like(self, actor_id, *, ap_id, note=None):
        return reacted(
            "Like",
            note or self.note,
            remote_brief(a_peer(actor_id, username=actor_id.rsplit("/", 1)[-1])),
            ap_id=ap_id,
        )

    def lines(self):
        return lines_for(list(group_stream(self.alice)), self.alice)

    def test_two_people_liking_one_post_make_one_line(self):
        self.like(BOB, ap_id="https://peer.example/likes/1")
        self.like(CAROL, ap_id="https://third.example/likes/1")

        lines = self.lines()
        self.assertEqual(len(lines), 1)
        self.assertEqual(lines[0]["total"], 2)
        self.assertEqual(len(lines[0]["faces"]), 2)

    def test_a_like_past_the_window_opens_a_second_line(self):
        first = self.like(BOB, ap_id="https://peer.example/likes/1")
        long_ago = timezone.now() - GROUP_WINDOW - timedelta(minutes=1)
        Notification.objects.filter(pk=first.pk).update(
            created_at=long_ago, group_opened_at=long_ago
        )

        self.like(CAROL, ap_id="https://third.example/likes/1")

        self.assertEqual(len(self.lines()), 2)

    def test_a_pile_is_bounded_by_when_it_opened_not_by_its_last_arrival(self):
        opened = timezone.now() - GROUP_WINDOW + timedelta(minutes=5)
        first = self.like(BOB, ap_id="https://peer.example/likes/1")
        Notification.objects.filter(pk=first.pk).update(created_at=opened, group_opened_at=opened)
        # Still inside the window, so it joins — and carries the pile's age with
        # it rather than restarting the clock.
        second = self.like(CAROL, ap_id="https://third.example/likes/1")

        first.refresh_from_db()
        self.assertEqual(len(self.lines()), 1)
        self.assertEqual(second.group_opened_at, first.group_opened_at)

    def test_likes_on_two_posts_are_two_lines(self):
        other = a_post(self.alice, title="Arrival (2016)")
        self.like(BOB, ap_id="https://peer.example/likes/1")
        self.like(BOB, ap_id="https://peer.example/likes/2", note=other)

        self.assertEqual(len(self.lines()), 2)

    def test_the_same_activity_twice_is_one_line(self):
        self.like(BOB, ap_id="https://peer.example/likes/1")
        again = self.like(BOB, ap_id="https://peer.example/likes/1")

        self.assertIsNone(again)
        self.assertEqual(Notification.objects.count(), 1)

    def test_one_activity_can_concern_two_members(self):
        bea = a_member("bea")
        actor = remote_brief(a_peer(BOB))
        followed(self.alice, actor)
        followed(bea, actor)

        self.assertEqual(Notification.objects.count(), 2)

    def test_the_badge_counts_piles_not_rows(self):
        self.like(BOB, ap_id="https://peer.example/likes/1")
        self.like(CAROL, ap_id="https://third.example/likes/1")

        self.assertEqual(unread_count(self.alice), 1)

    def test_what_has_been_read_stops_counting(self):
        self.like(BOB, ap_id="https://peer.example/likes/1")
        profile = self.alice.userprofile
        profile.notifications_seen_at = timezone.now()
        profile.save()

        self.assertEqual(unread_count(self.alice), 0)


class WhoDidItTests(SimpleTestCase):
    def face(self, name):
        return Notification(actor_name=name, actor_handle=f"@{name}")

    def test_one_person_is_named(self):
        self.assertEqual(who_did_it([self.face("Alice")], 1), "Alice")

    def test_two_people_are_joined(self):
        said = who_did_it([self.face("Alice"), self.face("Bob")], 2)
        self.assertIn("Alice", said)
        self.assertIn("Bob", said)

    def test_past_two_the_rest_are_counted(self):
        faces = [self.face("Alice"), self.face("Bob"), self.face("Carol")]
        said = who_did_it(faces, 5)

        self.assertIn("Alice", said)
        self.assertIn("Bob", said)
        # Two named, three left over — and Carol is not named twice over.
        self.assertIn("3", said)
        self.assertNotIn("Carol", said)

    def test_a_handle_stands_in_for_a_missing_name(self):
        self.assertEqual(who_did_it([Notification(actor_handle="@bob")], 1), "@bob")
