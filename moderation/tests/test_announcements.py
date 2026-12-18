"""Announcements: publishing one, ending it, and every reader closing it for themselves."""

from datetime import timedelta
from unittest.mock import patch

from django.conf import settings
from django.contrib.sessions.models import Session
from django.core.cache import cache
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from moderation.models import (
    Announcement,
    AnnouncementDismissal,
    Capability,
    ModerationAction,
)
from moderation.selectors import (
    ANNOUNCEMENTS_GENERATION,
    LIVE_ANNOUNCEMENTS,
    running_announcements,
)
from moderation.services.instance import (
    announcement_dismiss,
    announcement_end,
    announcement_publish,
    announcement_update,
)
from users.models import UserProfile

from .harness import a_member, a_role, staff


class AnnouncementTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.herald = staff("herald", a_role("Heralds", 10, Capability.MANAGE_ANNOUNCEMENTS))

    def banner_of(self, client, page: str = "home") -> str:
        return client.get(reverse(page), follow=True).content.decode()

    def test_a_published_announcement_shows_on_the_pages_a_reader_lands_on_only(self):
        announcement_publish(by=self.herald, text="Maintenance tonight")
        member = self.client_class()
        member.force_login(a_member("alice"))

        self.assertIn("Maintenance tonight", self.banner_of(self.client))
        self.assertNotIn("Maintenance tonight", self.banner_of(self.client, "search"))
        for feed in ("subscribed_timeline", "local_timeline", "network_timeline"):
            self.assertIn("Maintenance tonight", self.banner_of(member, feed))
        self.assertNotIn("Maintenance tonight", self.banner_of(member, "search"))
        line = ModerationAction.objects.get()
        self.assertEqual(line.kind, ModerationAction.Kind.ANNOUNCEMENT_PUBLISHED)

    def test_one_still_to_come_or_over_shows_nowhere(self):
        now = timezone.now()
        announcement_publish(by=self.herald, text="Later", starts_at=now + timedelta(days=1))
        announcement_publish(
            by=self.herald,
            text="Gone",
            starts_at=now - timedelta(days=2),
            ends_at=now - timedelta(days=1),
        )

        page = self.banner_of(self.client)

        self.assertNotIn("Later", page)
        self.assertNotIn("Gone", page)

    def test_ending_one_takes_it_down_at_once(self):
        running = announcement_publish(by=self.herald, text="Now")
        self.banner_of(self.client)

        with self.captureOnCommitCallbacks(execute=True):
            announcement_end(by=self.herald, announcement=running)

        self.assertNotIn("Now", self.banner_of(self.client))

    def test_ending_one_not_begun_means_it_never_shows(self):
        later = announcement_publish(
            by=self.herald,
            text="Later",
            starts_at=timezone.now() + timedelta(hours=1),
        )

        announcement_end(by=self.herald, announcement=later)

        later.refresh_from_db()
        self.assertEqual(later.ends_at, later.starts_at)

    def test_a_change_shows_at_once_though_the_list_is_cached(self):
        running = announcement_publish(by=self.herald, text="First wording")
        self.banner_of(self.client)

        with self.captureOnCommitCallbacks(execute=True):
            announcement_update(
                by=self.herald,
                announcement=running,
                text="Second wording",
                starts_at=running.starts_at,
                ends_at=None,
            )

        self.assertIn("Second wording", self.banner_of(self.client))

    def test_a_member_closes_it_for_all_their_devices(self):
        running = announcement_publish(by=self.herald, text="Hello all")
        member = a_member("alice")
        self.client.force_login(member)

        self.client.post(reverse("announcement_dismiss", args=[running.pk]), {"next": "/search/"})
        elsewhere = self.client_class()
        elsewhere.force_login(member)

        self.assertNotIn("Hello all", self.banner_of(elsewhere))

    def test_a_visitor_closes_it_for_their_session(self):
        running = announcement_publish(by=self.herald, text="Hello all")

        answer = self.client.post(
            reverse("announcement_dismiss", args=[running.pk]), {"next": "/search/"}
        )

        self.assertRedirects(answer, "/search/", fetch_redirect_response=False)
        self.assertNotIn("Hello all", self.banner_of(self.client))
        self.assertIn("Hello all", self.banner_of(self.client_class()))

    def test_closing_never_sends_anybody_off_this_site(self):
        running = announcement_publish(by=self.herald, text="Hello all")

        answer = self.client.post(
            reverse("announcement_dismiss", args=[running.pk]),
            {"next": "https://elsewhere.example/"},
        )

        self.assertRedirects(answer, "/", fetch_redirect_response=False)

    def test_the_staff_page_publishes_and_refuses_an_end_before_the_start(self):
        self.client.force_login(self.herald)
        now = timezone.localtime()

        refused = self.client.post(
            reverse("moderation_announcements"),
            {
                "text": "Backwards",
                "starts_at": now.strftime("%Y-%m-%dT%H:%M"),
                "ends_at": (now - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M"),
            },
        )
        published = self.client.post(
            reverse("moderation_announcements"),
            {"text": "Bonjour", "starts_at": now.strftime("%Y-%m-%dT%H:%M")},
        )

        self.assertEqual(refused.status_code, 400)
        self.assertRedirects(published, reverse("moderation_announcements"))
        self.assertEqual(Announcement.objects.get().text, "Bonjour")

    def test_a_page_with_no_announcement_asks_the_database_nothing_for_them(self):
        cache.clear()
        self.banner_of(self.client)

        with self.assertNumQueries(0):
            running_announcements()

    def test_ending_one_not_begun_twice_ends_it_once_and_lists_it_over(self):
        later = announcement_publish(
            by=self.herald,
            text="Later",
            starts_at=timezone.now() + timedelta(hours=1),
        )

        self.assertTrue(announcement_end(by=self.herald, announcement=later))
        self.assertFalse(announcement_end(by=self.herald, announcement=later))

        ended = ModerationAction.objects.filter(kind=ModerationAction.Kind.ANNOUNCEMENT_ENDED)
        self.assertEqual(ended.count(), 1)
        self.client.force_login(self.herald)
        listed = self.client.get(reverse("moderation_announcements"))
        self.assertContains(listed, "Over")
        self.assertNotContains(listed, reverse("moderation_announcement_end", args=[later.pk]))

    def test_what_a_visitor_closed_stays_closed_once_they_sign_in(self):
        running = announcement_publish(by=self.herald, text="Hello all")
        self.client.post(reverse("announcement_dismiss", args=[running.pk]))

        self.client.force_login(a_member("alice"))

        self.assertNotIn("Hello all", self.banner_of(self.client))

    def test_a_visitor_closing_one_costs_the_database_no_session(self):
        running = announcement_publish(by=self.herald, text="Hello all")

        for _ in range(5):
            self.client_class().post(reverse("announcement_dismiss", args=[running.pk]))

        self.assertFalse(Session.objects.exists())

    def test_only_a_running_announcement_can_be_closed(self):
        gone = announcement_publish(
            by=self.herald,
            text="Gone",
            starts_at=timezone.now() - timedelta(days=2),
            ends_at=timezone.now() - timedelta(days=1),
        )

        answer = self.client.post(reverse("announcement_dismiss", args=[gone.pk]))

        self.assertEqual(answer.status_code, 404)

    def test_a_list_read_before_a_change_and_kept_after_it_is_never_served(self):
        running = announcement_publish(by=self.herald, text="Now")
        stale = list(running_announcements())
        old_key = LIVE_ANNOUNCEMENTS.format(generation=cache.get(ANNOUNCEMENTS_GENERATION))

        with self.captureOnCommitCallbacks(execute=True):
            announcement_end(by=self.herald, announcement=running)
        cache.set(old_key, stale, 300)

        self.assertEqual(running_announcements(), [])

    def test_the_form_says_which_time_zone_it_reads(self):
        self.client.force_login(self.herald)

        page = self.client.get(reverse("moderation_announcements"))

        self.assertContains(page, settings.TIME_ZONE)
        UserProfile.objects.filter(user=self.herald).update(time_zone="Asia/Tokyo")
        self.assertContains(self.client.get(reverse("moderation_announcements")), "Asia/Tokyo")

    def test_a_generation_the_cache_lost_is_replaced_not_reused(self):
        running = announcement_publish(by=self.herald, text="Now")
        running_announcements()
        cache.delete(ANNOUNCEMENTS_GENERATION)

        with self.captureOnCommitCallbacks(execute=True):
            announcement_end(by=self.herald, announcement=running)

        self.assertEqual(running_announcements(), [])

    def test_two_closings_crossing_each_other_do_not_fail(self):
        running = announcement_publish(by=self.herald, text="Hello all")
        member = a_member("alice")
        AnnouncementDismissal.objects.create(user=member, announcement=running)
        nothing_seen_yet = AnnouncementDismissal.objects.none()

        with patch.object(AnnouncementDismissal.objects, "filter", return_value=nothing_seen_yet):
            announcement_dismiss(user=member, announcement_ids={running.pk})

        self.assertEqual(AnnouncementDismissal.objects.filter(user=member).count(), 1)
