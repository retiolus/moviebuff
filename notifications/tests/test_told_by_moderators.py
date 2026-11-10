"""What the server says to a member itself: drawn without a face, counted, pushed on one switch."""

import json

from django.test import TestCase, override_settings
from django.urls import reverse

from notifications.models import Notification, PushDevice
from notifications.push import payload_for
from notifications.selectors import group_stream, lines_for, unread_count
from notifications.services import tell_member
from notifications.tasks import wake_devices, wanted

from .harness import a_member

CONFIGURED = {
    "WEBPUSH_PUBLIC_KEY": "a-public-key",
    "WEBPUSH_PRIVATE_KEY": "a-private-key",
    "WEBPUSH_CONTACT": "mailto:admin@example.com",
    "WEBPUSH_ENABLED": True,
    "ACTIVITYPUB_ENABLED": True,
    "ACTIVITYPUB_DOMAIN": "https://example.com",
    "ROOT_URLCONF": "moviebuff.urls",
}

STANDING = "/accounts/standing/"

SENTENCES = [
    (Notification.DECISION, "warn", "The moderators warned you."),
    (Notification.DECISION, "limit", "The moderators limited your account."),
    (Notification.DECISION, "freeze", "The moderators froze your account."),
    (Notification.DECISION, "suspend", "The moderators suspended your account."),
    (
        Notification.DECISION,
        "lift",
        "The moderators lifted the restriction on your account.",
    ),
    (Notification.DECISION, "remove", "The moderators removed one of your entries."),
    (
        Notification.OUTCOME,
        "action_taken",
        "A report you sent was closed: the moderators acted on it.",
    ),
    (
        Notification.OUTCOME,
        "no_violation",
        "A report you sent was closed: the moderators found it breaks neither the law "
        "nor this server&#x27;s rules.",
    ),
    (
        Notification.OUTCOME,
        "",
        "A report you sent was closed: the moderators dealt with it.",
    ),
    (Notification.APPEAL, "accepted", "Your appeal was accepted."),
    (Notification.APPEAL, "rejected", "Your appeal was turned down."),
    (Notification.EXPORT, "", "Your data export is ready to download."),
    (
        Notification.UNPLACED,
        "Jellyfin",
        "Jellyfin sent titles nothing here could place. Say what they are.",
    ),
    (
        Notification.UNPLACED,
        "",
        "Your media server sent titles nothing here could place. Say what they are.",
    ),
]


@override_settings(**CONFIGURED)
class ToldByTheServerTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.alice = a_member("alice")

    def setUp(self):
        self.client.force_login(self.alice)

    def tell(self, kind, detail="", key="one", url=STANDING):
        return tell_member(self.alice, kind=kind, key=key, url=url, detail=detail)

    def lines(self):
        return lines_for(list(group_stream(self.alice)), self.alice)

    def test_every_kind_is_drawn_in_words_with_no_face(self):
        for number, (kind, detail, words) in enumerate(SENTENCES):
            with self.subTest(kind=kind, detail=detail):
                Notification.objects.all().delete()
                self.tell(kind, detail, key=f"e{number}")

                response = self.client.get(reverse("notifications"))

                self.assertContains(response, words)
                self.assertNotContains(response, "notif-face")
                self.assertNotContains(response, "bi-person-fill")
                # The code the row keeps is not a word a reader is shown.
                if detail:
                    self.assertNotContains(response, f">{detail}<")

    def test_a_decision_leads_to_why_and_an_outcome_to_nothing_else(self):
        self.tell(Notification.DECISION, "warn", key="d", url=STANDING)
        self.tell(Notification.OUTCOME, "no_violation", key="o", url=reverse("notifications"))

        by_kind = {line["kind"]: line for line in self.lines()}

        self.assertEqual(by_kind["decision"]["said_link"], "Read why")
        self.assertEqual(by_kind["decision"]["subject_url"], STANDING)
        self.assertEqual(by_kind["outcome"]["said_link"], "")
        self.assertContains(self.client.get(reverse("notifications")), f'href="{STANDING}"')

    def test_an_unknown_code_still_says_something(self):
        self.tell(Notification.DECISION, "something-new")

        self.assertTrue(self.lines()[0]["said"])

    def test_no_actor_does_not_hide_the_row(self):
        self.tell(Notification.APPEAL, "accepted")

        self.assertEqual(Notification.objects.get().actor_id, "")
        self.assertEqual(len(self.lines()), 1)
        self.assertEqual(unread_count(self.alice), 1)

    def test_each_event_is_a_pile_of_its_own_and_counts_once(self):
        self.tell(Notification.DECISION, "warn", key="decision:1")
        self.tell(Notification.DECISION, "warn", key="decision:2")

        self.assertEqual(unread_count(self.alice), 2)
        self.assertEqual(len(self.lines()), 2)

    def test_the_same_event_told_twice_is_one_notification(self):
        self.assertTrue(self.tell(Notification.EXPORT, key="export:4"))
        self.assertFalse(self.tell(Notification.EXPORT, key="export:4"))

        self.assertEqual(Notification.objects.count(), 1)

    def test_the_page_marks_them_read_and_the_count_falls_to_nothing(self):
        self.tell(Notification.EXPORT)
        self.assertEqual(unread_count(self.alice), 1)

        self.client.get(reverse("notifications"))

        self.alice.userprofile.refresh_from_db()
        self.assertEqual(unread_count(self.alice), 0)

    def test_the_moderators_tab_holds_them_and_nothing_else(self):
        self.tell(Notification.DECISION, "warn")

        shown = self.client.get(reverse("notifications"), {"kind": "moderators"})
        other = self.client.get(reverse("notifications"), {"kind": "likes"})

        self.assertContains(shown, "The moderators warned you.")
        self.assertNotContains(other, "The moderators warned you.")

    def test_a_kind_the_server_does_not_tell_is_refused(self):
        with self.assertRaises(ValueError):
            self.tell(Notification.LIKE)


@override_settings(**CONFIGURED)
class PushedForModerationTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.alice = a_member("alice")
        PushDevice.objects.create(
            user=cls.alice, endpoint="https://push.example/send/abc", p256dh="pub", auth="s"
        )

    def told(self, kind=Notification.DECISION, detail="warn"):
        tell_member(self.alice, kind=kind, key="k", url=STANDING, detail=detail)
        return Notification.objects.get()

    def switch(self, value):
        profile = self.alice.userprofile
        profile.push_on_moderation = value
        profile.save()

    def test_all_four_kinds_follow_the_one_switch(self):
        for kind in (
            Notification.DECISION,
            Notification.OUTCOME,
            Notification.APPEAL,
            Notification.EXPORT,
        ):
            with self.subTest(kind=kind):
                Notification.objects.all().delete()
                self.switch(True)
                row = self.told(kind, "")
                self.assertTrue(wanted(row))
                self.assertEqual(wake_devices(row.pk), 1)

                self.switch(False)
                # Read afresh: the row would keep the profile it first loaded.
                row = Notification.objects.get()
                self.assertFalse(wanted(row))
                self.assertEqual(wake_devices(row.pk), 0)

    def test_the_push_names_no_one_and_carries_no_code(self):
        body = json.loads(payload_for(self.told()))

        self.assertEqual(body["title"], "The moderators warned you.")
        self.assertEqual(body["body"], "")
        self.assertEqual(body["url"], f"https://example.com{STANDING}")

    def test_an_outcome_opens_the_notifications(self):
        row = self.told(Notification.OUTCOME, "action_taken")
        row.subject_url = reverse("notifications")
        row.save()

        self.assertEqual(json.loads(payload_for(row))["url"], "https://example.com/notifications/")

    def test_the_settings_panel_offers_the_switch_and_saves_it(self):
        self.client.force_login(self.alice)
        response = self.client.get(reverse("settings"), {"tab": "notifications"})
        self.assertContains(response, "What the moderators tell me")

        self.client.post(reverse("settings"), {"tab": "notifications"})

        self.alice.userprofile.refresh_from_db()
        self.assertFalse(self.alice.userprofile.push_on_moderation)


class PushedForTitlesToSortTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.alice = a_member("alice")

    def test_its_own_switch_on_by_default_governs_it(self):
        tell_member(self.alice, kind=Notification.UNPLACED, key="k", url="/connections/to-sort/")
        self.assertTrue(wanted(Notification.objects.get()))

        profile = self.alice.userprofile
        profile.push_on_unplaced = False
        profile.save()

        self.assertFalse(wanted(Notification.objects.get()))

    def test_it_is_not_filed_with_the_moderators(self):
        self.client.force_login(self.alice)
        tell_member(self.alice, kind=Notification.UNPLACED, key="k", url="/connections/to-sort/")

        shown = self.client.get(reverse("notifications"), {"kind": "moderators"})

        self.assertNotContains(shown, "sent titles nothing here could place")
