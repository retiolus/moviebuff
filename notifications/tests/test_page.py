"""The page itself: what it lists, what the filter narrows, and when it is read."""

from django.test import TestCase, override_settings
from django.urls import reverse

from notifications.models import Notification
from notifications.services import followed, marked, remote_brief

from .harness import a_member, a_peer, a_post

BOB = "https://peer.example/users/bob"
CAROL = "https://third.example/users/carol"


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class NotificationPageTests(TestCase):
    def setUp(self):
        self.alice = a_member("alice")
        self.note = a_post(self.alice)
        self.bob = remote_brief(a_peer(BOB))
        self.carol = remote_brief(a_peer(CAROL, username="carol", name="Carol"))

    def a_like(self, actor=None, ap_id="https://peer.example/likes/1"):
        return marked("Like", self.note, actor or self.bob, ap_id=ap_id)

    def test_a_guest_is_sent_to_sign_in(self):
        response = self.client.get(reverse("notifications"))

        self.assertEqual(response.status_code, 302)
        self.assertIn("/login/", response["Location"])

    def test_the_page_lists_what_happened(self):
        self.a_like()
        self.client.force_login(self.alice)

        response = self.client.get(reverse("notifications"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Dune (2021)")
        self.assertContains(response, "Bob")

    def test_an_empty_page_says_so_rather_than_showing_nothing(self):
        self.client.force_login(self.alice)

        response = self.client.get(reverse("notifications"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Nothing has happened yet")

    def test_the_filter_narrows_to_one_kind(self):
        self.a_like()
        followed(self.alice, self.carol)
        self.client.force_login(self.alice)

        response = self.client.get(reverse("notifications"), {"kind": "follows"})

        self.assertEqual(len(response.context["lines"]), 1)
        self.assertEqual(response.context["lines"][0]["kind"], Notification.FOLLOW)

    def test_a_filter_nobody_offers_shows_everything(self):
        self.a_like()
        followed(self.alice, self.carol)
        self.client.force_login(self.alice)

        response = self.client.get(reverse("notifications"), {"kind": "nonsense"})

        self.assertEqual(response.context["chosen"], "")
        self.assertEqual(len(response.context["lines"]), 2)

    def test_what_was_new_is_still_drawn_as_new_this_once(self):
        self.a_like()
        self.client.force_login(self.alice)

        response = self.client.get(reverse("notifications"))

        self.assertTrue(response.context["lines"][0]["unread"])

    def test_opening_the_page_marks_it_read(self):
        self.a_like()
        self.client.force_login(self.alice)

        self.client.get(reverse("notifications"))

        self.alice.userprofile.refresh_from_db()
        self.assertIsNotNone(self.alice.userprofile.notifications_seen_at)
        response = self.client.get(reverse("notifications"))
        self.assertFalse(response.context["lines"][0]["unread"])

    def test_reading_further_back_does_not_mark_anything_read(self):
        for index in range(40):
            marked(
                "Like",
                a_post(self.alice, title=f"Film {index}"),
                self.bob,
                ap_id=f"https://peer.example/likes/{index}",
            )
        self.client.force_login(self.alice)

        self.client.get(reverse("notifications"), {"page": 2})

        self.alice.userprofile.refresh_from_db()
        self.assertIsNone(self.alice.userprofile.notifications_seen_at)

    def test_a_scrolled_slice_answers_with_the_lines_alone(self):
        for index in range(40):
            marked(
                "Like",
                a_post(self.alice, title=f"Film {index}"),
                self.bob,
                ap_id=f"https://peer.example/likes/{index}",
            )
        self.client.force_login(self.alice)

        response = self.client.get(
            reverse("notifications"), {"page": 2}, headers={"hx-request": "true"}
        )

        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, "<html")
        self.assertContains(response, "notif-line")
