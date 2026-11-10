"""The light or dark scheme a member reads the site in."""

from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse

from users.models import Appearance, UserProfile, get_or_create_profile


class AppearanceSettingTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user(username="alice", password="pw")

    def setUp(self):
        self.client.force_login(self.user)

    def _account_post(self, **extra):
        return self.client.post(
            reverse("settings"),
            {"tab": "account", "display_name": "", "summary": "", "website": "", **extra},
        )

    def _stored(self):
        return UserProfile.objects.get(user=self.user).appearance

    def test_a_member_who_never_chose_follows_their_device(self):
        self.assertEqual(get_or_create_profile(self.user).appearance, Appearance.AUTO)

    def test_choosing_dark_stores_it(self):
        self._account_post(appearance="dark")
        self.assertEqual(self._stored(), Appearance.DARK)

    def test_a_scheme_the_theme_does_not_have_is_refused(self):
        UserProfile.objects.filter(user=self.user).update(appearance=Appearance.LIGHT)
        self._account_post(appearance="sepia")
        self.assertEqual(self._stored(), Appearance.LIGHT)

    def test_a_post_without_the_field_leaves_the_choice_alone(self):
        UserProfile.objects.filter(user=self.user).update(appearance=Appearance.DARK)
        self._account_post()
        self.assertEqual(self._stored(), Appearance.DARK)

    def test_the_settings_panel_offers_every_scheme_and_marks_the_chosen_one(self):
        UserProfile.objects.filter(user=self.user).update(appearance=Appearance.DARK)
        body = self.client.get(reverse("settings")).content.decode()
        for value in Appearance.values:
            self.assertIn(f'value="{value}"', body)
        self.assertIn('<option value="dark" selected>', body)


class AppearanceOnThePageTests(TestCase):
    def test_a_chosen_scheme_is_written_into_the_page(self):
        # So that it holds with scripting off.
        user = User.objects.create_user(username="alice", password="pw")
        get_or_create_profile(user)
        UserProfile.objects.filter(user=user).update(appearance=Appearance.DARK)
        self.client.force_login(user)
        body = self.client.get(reverse("settings")).content.decode()
        self.assertIn('data-appearance="dark" data-bs-theme="dark"', body)

    def test_a_guest_is_left_to_their_device(self):
        body = self.client.get(reverse("local_timeline")).content.decode()
        self.assertIn('data-appearance="auto"', body)
        self.assertNotIn("data-bs-theme=", body.split("<head>")[0])
