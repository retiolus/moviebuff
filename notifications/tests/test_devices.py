"""What a browser may say about itself, and what the panel does with it."""

from unittest.mock import patch

from django.test import TestCase, override_settings
from django.urls import reverse

from notifications.models import PushDevice

from .harness import a_member

ENDPOINT = "https://push.example/send/abc123"

CONFIGURED = {
    "WEBPUSH_PUBLIC_KEY": "a-public-key",
    "WEBPUSH_PRIVATE_KEY": "a-private-key",
    "WEBPUSH_ENABLED": True,
    "ACTIVITYPUB_ENABLED": True,
    "ACTIVITYPUB_DOMAIN": "https://example.com",
    "ROOT_URLCONF": "moviebuff.urls",
}


def public_address():
    """Make whatever address a test posts look like a host on the open internet.

    Patched where the form reads it, not where it is written: the form imported
    the name, so replacing it in ``fedi.utils`` would leave the bound one alone.
    """
    return patch("notifications.forms.is_public_https_url", return_value=True)


@override_settings(**CONFIGURED)
class RememberingADeviceTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.alice = a_member("alice")
        cls.url = reverse("remember_device")
        cls.keys = {"endpoint": ENDPOINT, "p256dh": "pub", "auth": "secret"}

    def test_a_guest_may_not_subscribe_anything(self):
        with public_address():
            response = self.client.post(self.url, self.keys)

        self.assertEqual(response.status_code, 302)
        self.assertFalse(PushDevice.objects.exists())

    def test_it_is_not_something_a_link_can_do(self):
        self.client.force_login(self.alice)

        self.assertEqual(self.client.get(self.url).status_code, 405)

    def test_a_browser_is_taken_down_with_what_it_is(self):
        self.client.force_login(self.alice)

        with public_address():
            response = self.client.post(self.url, self.keys, HTTP_USER_AGENT="Firefox on Android")

        self.assertEqual(response.status_code, 204)
        device = PushDevice.objects.get()
        self.assertEqual(device.user, self.alice)
        self.assertEqual(device.endpoint, ENDPOINT)
        self.assertEqual(device.described_as, "Firefox on Android")

    def test_saying_it_again_leaves_one_row(self):
        self.client.force_login(self.alice)

        with public_address():
            self.client.post(self.url, self.keys)
            self.client.post(self.url, dict(self.keys, p256dh="rotated"))

        device = PushDevice.objects.get()
        # The browser replaced its own keys; the row follows rather than doubling.
        self.assertEqual(device.p256dh, "rotated")

    def test_an_address_this_server_will_not_write_to_is_refused(self):
        self.client.force_login(self.alice)

        # The endpoint is written by whoever is signed in. Without the guard the
        # send task would dial it once, out of band, and report the answer back.
        response = self.client.post(self.url, dict(self.keys, endpoint="https://localhost/send/1"))

        self.assertEqual(response.status_code, 400)
        self.assertFalse(PushDevice.objects.exists())

    def test_a_server_with_no_key_takes_no_subscription(self):
        self.client.force_login(self.alice)

        with override_settings(WEBPUSH_ENABLED=False), public_address():
            response = self.client.post(self.url, self.keys)

        self.assertEqual(response.status_code, 503)
        self.assertFalse(PushDevice.objects.exists())

    def test_nonsense_is_refused_rather_than_stored(self):
        self.client.force_login(self.alice)

        response = self.client.post(self.url, {"endpoint": "not-an-address"})

        self.assertEqual(response.status_code, 400)
        self.assertFalse(PushDevice.objects.exists())


@override_settings(**CONFIGURED)
class ForgettingADeviceTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.alice = a_member("alice")
        cls.bea = a_member("bea")
        cls.url = reverse("forget_device")
        cls.device = PushDevice.objects.create(
            user=cls.alice, endpoint=ENDPOINT, p256dh="pub", auth="secret"
        )

    def test_a_browser_takes_itself_back_by_its_own_address(self):
        self.client.force_login(self.alice)

        response = self.client.post(
            self.url, {"endpoint": ENDPOINT}, headers={"x-requested-with": "script"}
        )

        self.assertEqual(response.status_code, 204)
        self.assertFalse(PushDevice.objects.exists())

    def test_the_panel_removes_one_by_name_and_says_so(self):
        self.client.force_login(self.alice)

        response = self.client.post(self.url, {"device": self.device.pk}, follow=True)

        self.assertFalse(PushDevice.objects.exists())
        self.assertContains(response, "will not be notified again")

    def test_nobody_removes_somebody_else_device(self):
        self.client.force_login(self.bea)

        # A row id is not an access control, and the address is one anybody
        # could have copied out of their own browser.
        self.client.post(self.url, {"device": self.device.pk})
        self.client.post(self.url, {"endpoint": ENDPOINT})

        self.assertTrue(PushDevice.objects.filter(pk=self.device.pk).exists())

    def test_saying_nothing_removes_nothing(self):
        self.client.force_login(self.alice)

        response = self.client.post(self.url, {})

        self.assertEqual(response.status_code, 302)
        self.assertTrue(PushDevice.objects.exists())


@override_settings(**CONFIGURED)
class PanelTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.alice = a_member("alice")

    def setUp(self):
        self.client.force_login(self.alice)

    def panel(self):
        return self.client.get(reverse("settings"), {"tab": "notifications"})

    def test_the_panel_offers_every_kind_as_a_switch(self):
        response = self.panel()

        self.assertEqual(response.status_code, 200)
        for field in ("push_on_reply", "push_on_mention", "push_on_follow", "push_on_like"):
            self.assertContains(response, f'name="{field}"')

    def test_the_noisy_kinds_start_switched_off(self):
        drawn = self.panel().content.decode()

        def checked(field):
            mark = f'name="{field}"'
            return drawn[drawn.index(mark) : drawn.index(mark) + len(mark) + 10]

        self.assertIn("checked", checked("push_on_reply"))
        # Off out of the box: a phone that vibrates for a like is a phone whose
        # owner switches the whole thing off at the operating system.
        self.assertNotIn("checked", checked("push_on_like"))

    def test_a_switch_is_read_from_what_the_form_says(self):
        self.client.post(
            reverse("settings"), {"tab": "notifications", "push_on_like": "on"}, follow=True
        )

        self.alice.userprofile.refresh_from_db()
        profile = self.alice.userprofile
        self.assertTrue(profile.push_on_like)
        # Everything the form did not send is off, which is the only way a
        # switch can ever be turned back off again.
        self.assertFalse(profile.push_on_reply)

    def test_the_sound_starts_on_with_the_ding(self):
        response = self.panel()

        self.assertContains(response, 'name="plays_sound" checked')
        ding = 'value="ding" data-src="/static/notifications/sounds/ding.mp3"'
        self.assertContains(response, ding)
        self.assertContains(response, " selected>Ding</option>")
        # Played by a script, so offered only once one is there to play it.
        self.assertContains(response, 'data-sound-try="id_notification_sound" hidden')

    def test_the_sound_is_read_from_what_the_form_says(self):
        self.client.post(
            reverse("settings"), {"tab": "notifications", "notification_sound": "reel"}
        )
        self.client.post(
            reverse("settings"), {"tab": "notifications", "notification_sound": "/etc/passwd"}
        )

        profile = self.alice.userprofile
        profile.refresh_from_db()
        self.assertFalse(profile.plays_sound)
        self.assertEqual(profile.notification_sound, "reel")

    def test_every_page_carries_the_sound_chosen_and_none_once_it_is_off(self):
        profile = self.alice.userprofile
        profile.notification_sound = "marimba"
        profile.save()

        page = self.client.get(reverse("local_timeline"))

        self.assertContains(page, 'id="notif-sound" preload="none"')
        self.assertContains(page, "/static/notifications/sounds/marimba.mp3")
        self.assertContains(page, "notifications/live.js")
        # Asked from a tab in the background too, but only from there.
        self.assertContains(page, f'hx-get="{reverse("notification_count")}?away=1"')
        self.assertContains(page, 'hx-trigger="every 60s" data-poll="hidden"')

        profile.plays_sound = False
        profile.save()
        self.assertNotContains(self.client.get(reverse("local_timeline")), 'id="notif-sound"')

    def test_a_device_is_listed_and_can_be_removed_from_here(self):
        PushDevice.objects.create(
            user=self.alice,
            endpoint=ENDPOINT,
            p256dh="pub",
            auth="secret",
            described_as="Firefox on Android",
        )

        response = self.panel()

        self.assertContains(response, "Firefox on Android")
        self.assertContains(response, reverse("forget_device"))

    def test_a_device_is_named_by_its_browser_and_system(self):
        named = {
            "Mozilla/5.0 (iPhone; CPU iPhone OS 18_7 like Mac OS X) AppleWebKit/605.1.15 "
            "(KHTML, like Gecko) Version/27.3 Mobile/15E148 Safari/604.1": "Safari on iPhone",
            "Mozilla/5.0 (X11; Linux x86_64; rv:140.0) Gecko/20100101 Firefox/140.0": (
                "Firefox on Linux"
            ),
            "Mozilla/5.0 (Linux; Android 15) AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/142.0.0.0 Mobile Safari/537.36": "Chrome on Android",
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/142.0.0.0 Safari/537.36 Edg/142.0.0.0": "Edge on Windows",
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 "
            "(KHTML, like Gecko) Version/26.1 Safari/605.1.15": "Safari on macOS",
            "a client of its own": "a client of its own",
        }
        for agent, name in named.items():
            with self.subTest(name):
                PushDevice.objects.all().delete()
                PushDevice.objects.create(
                    user=self.alice,
                    endpoint=ENDPOINT,
                    p256dh="pub",
                    auth="secret",
                    described_as=agent,
                )
                response = self.panel()
                self.assertContains(response, name)
                if name != agent:
                    self.assertNotContains(response, "Mozilla/5.0")

    def test_a_server_with_no_key_says_so_rather_than_offering_a_dead_button(self):
        with override_settings(WEBPUSH_ENABLED=False):
            response = self.panel()

        self.assertContains(response, "has no key for sending notifications")
        self.assertNotContains(response, "data-push-enable")
        self.assertNotContains(response, 'data-push-state="install"')

    def test_an_iphone_in_a_tab_can_be_told_to_add_the_home_screen_first(self):
        response = self.panel()

        self.assertContains(response, 'data-push-state="install" hidden')
        self.assertContains(response, "only work from the Home Screen")

    def test_the_script_is_on_the_page_only_where_it_can_work(self):
        elsewhere = self.client.get(reverse("local_timeline"))
        self.assertContains(elsewhere, "notifications/push.js")

        with override_settings(WEBPUSH_ENABLED=False):
            self.assertNotContains(
                self.client.get(reverse("local_timeline")), "notifications/push.js"
            )

    def test_a_guest_is_offered_no_script(self):
        self.client.logout()

        page = self.client.get(reverse("local_timeline"))

        self.assertNotContains(page, "notifications/push.js")
        self.assertNotContains(page, "notifications/live.js")
