"""How the interface language is chosen."""

from django.conf import settings
from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse

from users.models import UserProfile


class LanguageChoiceTests(TestCase):
    """A stored choice, a cookie, and the browser header, in that order."""

    def setUp(self):
        self.user = get_user_model().objects.create_user(
            username="member", password="pwd", email="m@example.com"
        )

    def test_anonymous_visitor_keeps_the_language_they_pick(self):
        response = self.client.post(
            reverse("set_language"), {"language": "fr", "next": "/"}
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(
            response.cookies[settings.LANGUAGE_COOKIE_NAME].value, "fr"
        )

    def test_member_choice_is_stored_on_the_profile(self):
        self.client.force_login(self.user)
        self.client.post(reverse("set_language"), {"language": "fr", "next": "/"})
        self.assertEqual(
            UserProfile.objects.get(user=self.user).language, "fr"
        )

    def test_stored_choice_outranks_the_browser_header(self):
        """The whole point of storing one: the header no longer decides."""
        UserProfile.objects.filter(user=self.user).update(language="fr")
        self.client.force_login(self.user)
        response = self.client.get(reverse("settings"), HTTP_ACCEPT_LANGUAGE="en")
        self.assertEqual(response.context["request"].LANGUAGE_CODE, "fr")

    def test_no_stored_choice_leaves_the_browser_deciding(self):
        self.client.force_login(self.user)
        response = self.client.get(reverse("settings"), HTTP_ACCEPT_LANGUAGE="fr")
        self.assertEqual(response.context["request"].LANGUAGE_CODE, "fr")

    def test_language_dropped_from_settings_does_not_break_the_page(self):
        """A row can outlive the catalogue it points at."""
        UserProfile.objects.filter(user=self.user).update(language="fr")
        self.client.force_login(self.user)
        with override_settings(LANGUAGES=[("en", "English")]):
            response = self.client.get(reverse("settings"))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["request"].LANGUAGE_CODE, "en")

    def test_unknown_language_is_refused(self):
        response = self.client.post(
            reverse("set_language"), {"language": "xx", "next": "/"}
        )
        self.assertEqual(response.status_code, 400)

    def test_next_may_not_leave_this_site(self):
        response = self.client.post(
            reverse("set_language"),
            {"language": "fr", "next": "https://evil.example/"},
        )
        self.assertEqual(response["Location"], "/")

    def test_settings_page_saves_the_language(self):
        self.client.force_login(self.user)
        self.client.post(
            reverse("settings"), {"tab": "account", "language": "fr"}
        )
        self.assertEqual(UserProfile.objects.get(user=self.user).language, "fr")

    def test_a_form_without_the_field_leaves_the_choice_alone(self):
        """Absence is not a member clearing their choice."""
        UserProfile.objects.filter(user=self.user).update(language="fr")
        self.client.force_login(self.user)
        self.client.post(reverse("settings"), {"tab": "account"})
        self.assertEqual(UserProfile.objects.get(user=self.user).language, "fr")

    def test_clearing_the_choice_hands_it_back_to_the_browser(self):
        UserProfile.objects.filter(user=self.user).update(language="fr")
        self.client.force_login(self.user)
        self.client.post(reverse("settings"), {"tab": "account", "language": ""})
        self.assertEqual(UserProfile.objects.get(user=self.user).language, "")
