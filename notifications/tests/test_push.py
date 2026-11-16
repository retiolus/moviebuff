"""Reaching a device that is not looking at the page — and knowing when not to."""

import json
from unittest.mock import patch

from django.core.cache import cache
from django.core.checks import run_checks
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse

from connectors.webpush import Sent
from fedi.services.replies import post_reply
from notifications.checks import push_contact_is_accepted
from notifications.models import Notification, PushDevice
from notifications.push import payload_for, wanted, where_it_leads
from notifications.services import follow_requested, reacted, remote_brief
from notifications.tasks import deliver_push, wake_devices

from .harness import a_member, a_peer, a_post

BOB = "https://peer.example/users/bob"
ENDPOINT = "https://push.example/send/abc123"

CONFIGURED = {
    "WEBPUSH_PUBLIC_KEY": "a-public-key",
    "WEBPUSH_PRIVATE_KEY": "a-private-key",
    "WEBPUSH_CONTACT": "mailto:admin@example.com",
    "WEBPUSH_ENABLED": True,
    "ACTIVITYPUB_ENABLED": True,
    "ACTIVITYPUB_DOMAIN": "https://example.com",
    "ROOT_URLCONF": "moviebuff.urls",
}


@override_settings(**CONFIGURED)
class WhoIsToldTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.alice = a_member("alice")
        cls.note = a_post(cls.alice)
        cls.bob = remote_brief(a_peer(BOB))
        cls.device = PushDevice.objects.create(
            user=cls.alice, endpoint=ENDPOINT, p256dh="pub", auth="secret"
        )

    def a_like(self, ap_id="https://peer.example/likes/1"):
        return reacted("Like", self.note, self.bob, ap_id=ap_id)

    def test_a_kind_that_is_switched_off_wakes_nobody(self):
        # A like is off by default: being made to look at a phone because
        # somebody liked a review is how notifications get switched off for good.
        row = self.a_like()

        self.assertFalse(wanted(row))
        self.assertEqual(wake_devices(row.pk), 0)

    def test_a_kind_that_is_switched_on_reaches_every_device(self):
        PushDevice.objects.create(
            user=self.alice, endpoint=ENDPOINT + "-2", p256dh="pub", auth="secret"
        )
        profile = self.alice.userprofile
        profile.push_on_like = True
        profile.save()
        row = self.a_like()

        with patch("notifications.tasks.deliver_push.apply_async") as queued:
            self.assertEqual(wake_devices(row.pk), 2)

        self.assertEqual(queued.call_count, 2)
        # Held long enough for a page the member has open to have told them.
        self.assertEqual({call.kwargs["countdown"] for call in queued.call_args_list}, {30})

    def test_a_server_with_no_key_pushes_nothing(self):
        profile = self.alice.userprofile
        profile.push_on_like = True
        profile.save()
        row = self.a_like()

        with override_settings(WEBPUSH_ENABLED=False):
            self.assertEqual(wake_devices(row.pk), 0)

    def test_a_notification_that_has_gone_wakes_nobody(self):
        self.assertEqual(wake_devices(999999), 0)

    def test_the_send_is_queued_only_once_the_row_is_committed(self):
        profile = self.alice.userprofile
        profile.push_on_like = True
        profile.save()

        with (
            patch("notifications.tasks.deliver_push.apply_async") as queued,
            self.captureOnCommitCallbacks(execute=True),
        ):
            self.a_like()
            # Nothing has rung yet: the row is written but not committed.
            self.assertEqual(queued.call_count, 0)

        self.assertEqual(queued.call_count, 1)

    def test_the_same_activity_twice_rings_once(self):
        profile = self.alice.userprofile
        profile.push_on_like = True
        profile.save()

        with (
            patch("notifications.tasks.deliver_push.apply_async") as queued,
            self.captureOnCommitCallbacks(execute=True),
        ):
            self.a_like()
            self.a_like()

        self.assertEqual(queued.call_count, 1)


@override_settings(**CONFIGURED)
class DeliveryTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.alice = a_member("alice")
        cls.note = a_post(cls.alice)
        profile = cls.alice.userprofile
        profile.push_on_like = True
        profile.save()
        cls.row = reacted(
            "Like", cls.note, remote_brief(a_peer(BOB)), ap_id="https://peer.example/likes/1"
        )
        cls.device = PushDevice.objects.create(
            user=cls.alice, endpoint=ENDPOINT, p256dh="pub", auth="secret"
        )

    def send(self, answer):
        with patch("connectors.webpush.deliver", return_value=answer) as sent:
            taken = deliver_push(self.row.pk, self.device.pk)
        return taken, sent

    def test_a_message_that_is_taken_is_recorded_as_sent(self):
        taken, sent = self.send(Sent(ok=True, status=201, gone=False))

        self.assertTrue(taken)
        self.device.refresh_from_db()
        self.assertIsNotNone(self.device.last_sent_at)
        self.assertEqual(self.device.last_error, "")
        # The private key never travels as a task argument; it is lifted from
        # settings at the point of use.
        self.assertEqual(sent.call_args.kwargs["private_key"], "a-private-key")
        self.assertEqual(sent.call_args.kwargs["endpoint"], ENDPOINT)

    def test_the_contact_given_is_one_push_services_accept(self):
        # A contact the library refuses fails every message, and says so only
        # in the worker's log.
        for configured, given in (
            ("mailto:admin@example.com", "mailto:admin@example.com"),
            ("", "https://example.com"),
            ("https://code.example/someone/moviebuff", "https://example.com"),
        ):
            with self.subTest(configured=configured), override_settings(WEBPUSH_CONTACT=configured):
                _, sent = self.send(Sent(ok=True, status=201, gone=False))

                self.assertEqual(sent.call_args.kwargs["contact"], given)

    def test_a_device_its_service_says_is_gone_is_dropped(self):
        taken, _ = self.send(Sent(ok=False, status=410, gone=True))

        self.assertFalse(taken)
        # Nothing sweeps this table: writing to a device is the only way anybody
        # learns it is finished, so the discovery is acted on or lost.
        self.assertFalse(PushDevice.objects.exists())

    def test_a_service_that_is_merely_down_keeps_the_device_and_says_why(self):
        with patch("notifications.tasks.deliver_push.retry", side_effect=RuntimeError("retried")):
            with patch(
                "connectors.webpush.deliver",
                return_value=Sent(ok=False, status=503, gone=False, error="service down"),
            ):
                with self.assertRaises(RuntimeError):
                    deliver_push(self.row.pk, self.device.pk)

        self.device.refresh_from_db()
        self.assertEqual(self.device.last_error, "service down")

    def test_a_member_on_the_site_is_not_rung(self):
        # Any page of theirs in view, on any device, asked for its counts a
        # moment ago: the page has told them already.
        self.client.force_login(self.alice)
        self.client.get(reverse("notification_count"))

        taken, sent = self.send(Sent(ok=True, status=201, gone=False))

        self.assertFalse(taken)
        sent.assert_not_called()

    def test_a_notification_already_read_is_not_rung(self):
        # Read with the list, or on its own from a push on another device.
        self.client.force_login(self.alice)
        for opened in (reverse("notifications"), reverse("open_notification", args=[self.row.pk])):
            with self.subTest(opened=opened):
                Notification.objects.filter(pk=self.row.pk).update(read_at=None)
                self.alice.userprofile.__class__.objects.filter(user=self.alice).update(
                    notifications_seen_at=None
                )
                self.client.get(opened)
                cache.clear()

                taken, sent = self.send(Sent(ok=True, status=201, gone=False))

                self.assertFalse(taken)
                sent.assert_not_called()

    def test_a_device_that_has_gone_between_queueing_and_running(self):
        self.device.delete()

        with patch("connectors.webpush.deliver") as sent:
            self.assertFalse(deliver_push(self.row.pk, 999999))

        sent.assert_not_called()

    def test_a_server_with_no_key_sends_nothing(self):
        with override_settings(WEBPUSH_ENABLED=False), patch("connectors.webpush.deliver") as sent:
            self.assertFalse(deliver_push(self.row.pk, self.device.pk))

        sent.assert_not_called()


@override_settings(**CONFIGURED)
class ContactCheckTests(TestCase):
    """What ``manage.py check`` says about the contact, before anything is sent."""

    def warnings(self):
        return [message.id for message in push_contact_is_accepted(None)]

    def test_a_contact_push_services_accept_is_not_mentioned(self):
        for contact in ("mailto:admin@example.com", "https://example.com", ""):
            with self.subTest(contact=contact), override_settings(WEBPUSH_CONTACT=contact):
                self.assertEqual(self.warnings(), [])

    def test_a_contact_they_refuse_is_said_at_start_up(self):
        with override_settings(WEBPUSH_CONTACT="https://code.example/someone/moviebuff"):
            self.assertEqual(self.warnings(), ["notifications.W001"])

    def test_a_server_whose_own_address_is_refused_is_told_to_give_one(self):
        with override_settings(WEBPUSH_CONTACT="", ACTIVITYPUB_DOMAIN="https://localhost:8000"):
            self.assertEqual(self.warnings(), ["notifications.W002"])

    def test_a_server_that_sends_nothing_is_not_bothered(self):
        with override_settings(WEBPUSH_ENABLED=False, WEBPUSH_CONTACT="nonsense"):
            self.assertEqual(self.warnings(), [])

    def test_the_check_runs_with_the_others(self):
        with override_settings(WEBPUSH_CONTACT="nonsense"):
            found = [message.id for message in run_checks()]

        self.assertIn("notifications.W001", found)


@override_settings(**CONFIGURED)
class PayloadTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.alice = a_member("alice")
        cls.note = a_post(cls.alice)
        cls.row = reacted(
            "Like", cls.note, remote_brief(a_peer(BOB)), ap_id="https://peer.example/likes/1"
        )

    def test_the_words_are_the_ones_the_page_says(self):
        body = json.loads(payload_for(self.row))

        self.assertEqual(body["title"], "Bob liked your post.")
        self.assertEqual(body["body"], "Dune (2021)")

    def test_a_like_of_an_answer_says_it_was_the_answer(self):
        mine = post_reply(self.alice.fediactor, self.note, "Loved the sand")
        row = reacted(
            "Like", mine.ap_id, remote_brief(a_peer(BOB)), ap_id="https://peer.example/likes/2"
        )

        body = json.loads(payload_for(row))

        self.assertEqual(body["title"], "Bob liked your reply.")
        self.assertEqual(body["body"], "Loved the sand")

    def test_it_is_written_in_the_language_the_member_reads(self):
        profile = self.alice.userprofile
        profile.language = "fr"
        profile.save()
        self.row.refresh_from_db()

        body = json.loads(payload_for(self.row))

        self.assertEqual(body["title"], "Bob a aimé votre publication.")

    def test_it_leads_to_a_whole_address(self):
        # What a notification is about is kept as a whole address already, a
        # post's own id; a path, as an alert keeps, is made whole on this server.
        cases = [
            (self.row.subject_url, self.row.subject_url),
            ("/moderation/reports/", "https://example.com/moderation/reports/"),
        ]
        for kept, opened in cases:
            with self.subTest(kept=kept):
                self.row.subject_url = kept

                self.assertEqual(where_it_leads(self.row), opened)

    def test_tapping_it_goes_through_this_server_to_be_marked_read(self):
        url = json.loads(payload_for(self.row))["url"]

        self.assertEqual(
            url, f"https://example.com{reverse('open_notification', args=[self.row.pk])}"
        )

    def test_nothing_collapses_into_anything_else(self):
        other = reacted(
            "Like",
            a_post(self.alice, title="Arrival (2016)"),
            remote_brief(a_peer("https://third.example/users/carol", username="carol")),
            ap_id="https://third.example/likes/1",
        )

        self.assertNotEqual(
            json.loads(payload_for(self.row))["tag"], json.loads(payload_for(other))["tag"]
        )

    def test_a_request_says_who_asked_and_opens_where_it_is_answered(self):
        row = follow_requested(self.alice, remote_brief(a_peer(BOB)))

        body = json.loads(payload_for(row))

        self.assertEqual(body["title"], "Bob asked to follow you.")
        self.assertTrue(where_it_leads(row).endswith(reverse("follow_requests", args=["alice"])))


class UnknownKindTests(SimpleTestCase):
    def test_a_kind_nothing_maps_pushes_to_nobody(self):
        row = Notification(kind="something-else")

        self.assertFalse(wanted(row))
