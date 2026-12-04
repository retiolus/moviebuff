"""The page itself: what it lists, what the filter narrows, and when it is read."""

from unittest.mock import patch

from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from notifications.models import Notification
from notifications.presence import in_view
from notifications.selectors import unread_count
from notifications.services import followed, reacted, remote_brief, tell_member
from users.models import UserProfile

from .harness import a_member, a_peer, a_post

BOB = "https://peer.example/users/bob"
CAROL = "https://third.example/users/carol"
POLL_EVERY = "every 15s, visibilitychange from:document"


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class NotificationPageTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.alice = a_member("alice")
        cls.note = a_post(cls.alice)
        cls.bob = remote_brief(a_peer(BOB))
        cls.carol = remote_brief(a_peer(CAROL, username="carol", name="Carol"))

    def a_like(self, actor=None, ap_id="https://peer.example/likes/1"):
        return reacted("Like", self.note, actor or self.bob, ap_id=ap_id)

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

    def test_a_peer_named_by_no_handle_wears_the_fediverse_mark(self):
        # Nothing to read its server off but its address.
        self.a_like(remote_brief({"id": BOB, "type": "Person"}))
        self.client.force_login(self.alice)

        response = self.client.get(reverse("notifications"))

        self.assertContains(response, 'src="/static/img/avatar-fediverse.svg"')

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

    def test_a_push_opened_marks_that_one_read_and_leads_where_it_is_about(self):
        tapped = self.a_like()
        other = reacted(
            "Like",
            a_post(self.alice, title="Arrival (2016)"),
            self.bob,
            ap_id="https://peer.example/likes/2",
        )
        self.client.force_login(self.alice)

        response = self.client.get(reverse("open_notification", args=[tapped.pk]))

        self.assertRedirects(response, tapped.subject_url, fetch_redirect_response=False)
        tapped.refresh_from_db()
        self.assertIsNotNone(tapped.read_at)
        self.assertEqual(unread_count(self.alice), 1)
        lines = self.client.get(reverse("notifications")).context["lines"]
        self.assertEqual(
            {line["subject_url"]: line["unread"] for line in lines},
            {tapped.subject_url: False, other.subject_url: True},
        )

    def test_a_push_opens_only_its_own_members_notification(self):
        row = self.a_like()
        self.client.force_login(a_member("mallory"))

        response = self.client.get(reverse("open_notification", args=[row.pk]))

        self.assertEqual(response.status_code, 404)
        row.refresh_from_db()
        self.assertIsNone(row.read_at)

    def test_reading_further_back_does_not_mark_anything_read(self):
        for index in range(40):
            reacted(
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
            reacted(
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


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class ServerTabTests(TestCase):
    """The tab of what the server says, drawn only for whoever it has said something to."""

    TAB = '?kind=moderators"'

    @classmethod
    def setUpTestData(cls):
        cls.alice = a_member("alice")
        cls.note = a_post(cls.alice)
        cls.bob = remote_brief(a_peer(BOB))

    def setUp(self):
        self.client.force_login(self.alice)

    def test_a_member_the_server_never_told_anything_has_no_such_tab(self):
        reacted("Like", self.note, self.bob, ap_id="https://peer.example/likes/1")

        response = self.client.get(reverse("notifications"))

        self.assertNotContains(response, self.TAB)
        self.assertNotIn("moderators", [entry["key"] for entry in response.context["filters"]])

    def test_the_tab_appears_once_the_server_has_said_something(self):
        tell_member(self.alice, kind=Notification.EXPORT, key="export:1", url="/x/")

        response = self.client.get(reverse("notifications"))

        self.assertContains(response, self.TAB)
        self.assertContains(response, "Server")
        self.assertNotContains(response, "From the moderators")

    def test_a_line_the_member_no_longer_hears_does_not_draw_the_tab(self):
        # Titles to sort are the server speaking too, but filed under no tab.
        tell_member(self.alice, kind=Notification.UNPLACED, key="unplaced:1", url="/x/")

        response = self.client.get(reverse("notifications"))

        self.assertNotContains(response, self.TAB)

    def test_its_old_address_still_opens_it_even_empty(self):
        response = self.client.get(reverse("notifications"), {"kind": "moderators"})

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["chosen"], "moderators")
        self.assertContains(response, 'aria-current="page"')
        self.assertContains(response, self.TAB)

    # Outside the recap's window, whose banner reads more.
    @patch("recap.context_processors.banner", lambda user, today: None)
    def test_the_page_reads_a_fixed_number_of_queries_however_many_piles(self):
        for n in range(3):
            other = a_post(self.alice)
            reacted("Like", other, self.bob, ap_id=f"https://peer.example/likes/{n}")
            tell_member(self.alice, kind=Notification.DECISION, key=f"decision:{n}", url="/x/")
        tell_member(self.alice, kind=Notification.EXPORT, key="export:1", url="/x/")
        # Seen already today: the day's first visit writes once more.
        UserProfile.objects.filter(user=self.alice).update(last_seen_on=timezone.localdate())

        with self.assertNumQueries(QUERIES_FOR_THE_PAGE):
            response = self.client.get(reverse("notifications"))

        self.assertEqual(len(response.context["lines"]), 7)


# Session, member, profile twice, actor; piles, their faces, answers and posts; read marker;
# the server's tab; then what every page draws (titles to sort, an import left open, staff, badge,
# decision, notices).
QUERIES_FOR_THE_PAGE = 19


class PollingTests(TestCase):
    """What a page open in front of somebody asks for, and what comes back."""

    @classmethod
    def setUpTestData(cls):
        cls.alice = a_member("alice")
        cls.note = a_post(cls.alice)
        cls.bob = remote_brief(a_peer(BOB))

    def a_like(self, ap_id="https://peer.example/likes/1"):
        reacted("Like", self.note, self.bob, ap_id=ap_id)

    def test_a_guest_may_not_ask(self):
        response = self.client.get(reverse("notification_count"))

        self.assertEqual(response.status_code, 302)
        self.assertIn("/login/", response["Location"])

    def test_the_answer_replaces_both_counts_where_they_stand(self):
        self.a_like()
        self.client.force_login(self.alice)

        response = self.client.get(reverse("notification_count"))

        body = response.content.decode()
        self.assertIn('id="nav-badge-notifications"', body)
        self.assertIn('id="tab-badge-notifications"', body)
        # Nothing is swapped where the poll sits: every piece names the element it replaces.
        self.assertEqual(body.count('hx-swap-oob="true"'), 3)

    def test_a_page_in_view_is_the_member_being_here_and_one_behind_is_not(self):
        self.client.force_login(self.alice)

        self.client.get(reverse("notification_count"), {"away": "1"})
        self.assertFalse(in_view(self.alice.pk))

        self.client.get(reverse("notification_count"))
        self.assertTrue(in_view(self.alice.pk))

    def test_a_page_going_out_of_view_stops_holding_pushes_unless_another_is_in_view(self):
        self.client.force_login(self.alice)
        count, left = reverse("notification_count"), reverse("notification_page_left")
        self.client.get(count, {"page_id": "phone"})
        self.client.get(count, {"page_id": "desk"})

        self.assertEqual(self.client.post(left, {"page_id": "phone"}).status_code, 204)
        self.assertTrue(in_view(self.alice.pk))

        self.client.post(left, {"page_id": "desk"})
        self.assertFalse(in_view(self.alice.pk))

    def test_a_page_says_it_left_only_by_post(self):
        self.client.force_login(self.alice)

        self.assertEqual(self.client.get(reverse("notification_page_left")).status_code, 405)

    def test_the_answer_names_the_newest_line_worth_a_sound(self):
        self.client.force_login(self.alice)
        profile = self.alice.userprofile

        def ring():
            body = self.client.get(reverse("notification_count"), {"away": "1"}).content
            return body.decode().split('data-ring="')[1].split('"')[0]

        self.a_like()
        # The same switches as a push: a like is off out of the box.
        self.assertEqual(ring(), "")

        profile.push_on_like = True
        profile.save()
        newest = Notification.objects.get(recipient=self.alice).pk
        self.assertEqual(ring(), str(newest))

        # Read on another device: nothing left to ring for.
        self.client.get(reverse("notifications"))
        self.assertEqual(ring(), "")
        self.a_like(ap_id="https://peer.example/likes/2")
        self.assertEqual(ring(), str(Notification.objects.latest("pk").pk))

        profile.refresh_from_db()
        profile.plays_sound = False
        profile.save()
        self.assertEqual(ring(), "")

    def test_an_empty_answer_hides_the_counts_rather_than_dropping_them(self):
        self.client.force_login(self.alice)

        response = self.client.get(reverse("notification_count"))

        self.assertContains(response, "app-nav-badge d-none")

    def test_the_list_is_told_what_arrived_under_it(self):
        self.a_like()
        self.client.force_login(self.alice)

        response = self.client.get(reverse("notification_count"), {"on": "list"})

        self.assertContains(response, 'id="notif-fresh"')
        self.assertContains(response, "1 new notification")

    def test_nothing_new_leaves_the_offer_empty(self):
        self.client.force_login(self.alice)

        response = self.client.get(reverse("notification_count"), {"on": "list"})

        self.assertContains(response, 'id="notif-fresh"')
        self.assertNotContains(response, "new notification")

    def test_the_offer_leads_back_to_the_list_being_read(self):
        self.a_like()
        self.client.force_login(self.alice)

        response = self.client.get(reverse("notification_count"), {"on": "list", "kind": "likes"})

        self.assertContains(response, f'href="{reverse("notifications")}?kind=likes"')
        # Opening it marks every kind read, so a list of one kind never fills itself in.
        self.assertNotContains(response, "data-fresh-lines")

    def test_the_offer_reopens_the_whole_list_in_place(self):
        # The page a visitor gets, not a slice: a request with htmx's headers is answered a slice.
        self.a_like()
        self.client.force_login(self.alice)

        response = self.client.get(reverse("notification_count"), {"on": "list"})

        self.assertContains(response, f'hx-get="{reverse("notifications")}"')
        self.assertContains(response, """hx-request='{"noHeaders": true}'""")
        self.assertContains(response, 'hx-select="#tab-panel"')
        self.assertContains(response, "data-fresh-lines")

    def test_a_filter_nobody_offers_cannot_be_written_into_the_address(self):
        self.a_like()
        self.client.force_login(self.alice)

        response = self.client.get(
            reverse("notification_count"), {"on": "list", "kind": "//evil.example"}
        )

        self.assertContains(response, f'href="{reverse("notifications")}"')
        self.assertNotContains(response, "evil.example")

    def test_a_page_carries_the_poll_and_the_list_asks_for_more(self):
        self.client.force_login(self.alice)

        elsewhere = self.client.get(reverse("local_timeline"))
        here = self.client.get(reverse("notifications"))
        # A page whose own words are called "query" keeps them to itself.
        searched = self.client.get(reverse("search"), {"q": "@jaws"})
        self.assertContains(searched, f'hx-get="{reverse("notification_count")}"')
        self.assertNotContains(searched, "count@jaws")

        self.assertContains(elsewhere, f'hx-get="{reverse("notification_count")}"')
        self.assertContains(here, f'hx-get="{reverse("notification_count")}?on=list')
        for page in (elsewhere, here):
            # As a page opens, often enough after that a like shows up while it
            # is read, and at once when the reader comes back to the tab.
            self.assertContains(page, f'hx-trigger="load, {POLL_EVERY}"')
        # Somewhere to put the offer, empty until there is one.
        self.assertContains(here, 'id="notif-fresh"')
