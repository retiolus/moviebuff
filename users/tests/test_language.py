"""How the interface language is chosen, and that the catalogues can serve it."""

from pathlib import Path

from django.conf import settings
from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse

from users.models import UserProfile


class LanguageChoiceTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user(
            username="member", password="pwd", email="m@example.com"
        )

    def test_anonymous_visitor_keeps_the_language_they_pick(self):
        response = self.client.post(reverse("set_language"), {"language": "fr", "next": "/"})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.cookies[settings.LANGUAGE_COOKIE_NAME].value, "fr")

    def test_member_choice_is_stored_on_the_profile(self):
        self.client.force_login(self.user)
        self.client.post(reverse("set_language"), {"language": "fr", "next": "/"})
        self.assertEqual(UserProfile.objects.get(user=self.user).language, "fr")

    def test_stored_choice_outranks_the_browser_header(self):
        UserProfile.objects.filter(user=self.user).update(language="fr")
        self.client.force_login(self.user)
        response = self.client.get(reverse("settings"), HTTP_ACCEPT_LANGUAGE="en")
        self.assertEqual(response.context["request"].LANGUAGE_CODE, "fr")

    def test_no_stored_choice_leaves_the_browser_deciding(self):
        self.client.force_login(self.user)
        response = self.client.get(reverse("settings"), HTTP_ACCEPT_LANGUAGE="fr")
        self.assertEqual(response.context["request"].LANGUAGE_CODE, "fr")

    def test_a_browser_that_asks_for_nothing_falls_back_to_the_settings(self):
        """The last step of the order; asserted through an override, not the shipped value."""
        self.client.force_login(self.user)
        with override_settings(LANGUAGE_CODE="fr"):
            response = self.client.get(reverse("settings"), HTTP_ACCEPT_LANGUAGE="")
        self.assertEqual(response.context["request"].LANGUAGE_CODE, "fr")

    def test_language_dropped_from_settings_does_not_break_the_page(self):
        UserProfile.objects.filter(user=self.user).update(language="fr")
        self.client.force_login(self.user)
        with override_settings(LANGUAGES=[("en", "English")]):
            response = self.client.get(reverse("settings"))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["request"].LANGUAGE_CODE, "en")

    def test_unknown_language_is_refused(self):
        response = self.client.post(reverse("set_language"), {"language": "xx", "next": "/"})
        self.assertEqual(response.status_code, 400)

    def test_next_may_not_leave_this_site(self):
        response = self.client.post(
            reverse("set_language"),
            {"language": "fr", "next": "https://evil.example/"},
        )
        self.assertEqual(response["Location"], "/")

    def test_both_language_menus_name_each_language_in_itself(self):
        self.client.force_login(self.user)

        response = self.client.get(reverse("settings"), HTTP_ACCEPT_LANGUAGE="en")

        for option in ('<option value="eu">Euskara</option>', '<option value="ca">Català</option>'):
            self.assertContains(response, option, count=2, html=True)
        self.assertNotContains(response, "Basque")
        self.assertNotContains(response, "Catalan")

    def test_settings_page_saves_the_language(self):
        self.client.force_login(self.user)
        self.client.post(reverse("settings"), {"tab": "account", "language": "fr"})
        self.assertEqual(UserProfile.objects.get(user=self.user).language, "fr")

    def test_a_form_without_the_field_leaves_the_choice_alone(self):
        UserProfile.objects.filter(user=self.user).update(language="fr")
        self.client.force_login(self.user)
        self.client.post(reverse("settings"), {"tab": "account"})
        self.assertEqual(UserProfile.objects.get(user=self.user).language, "fr")

    def test_clearing_the_choice_hands_it_back_to_the_browser(self):
        UserProfile.objects.filter(user=self.user).update(language="fr")
        self.client.force_login(self.user)
        self.client.post(reverse("settings"), {"tab": "account", "language": ""})
        self.assertEqual(UserProfile.objects.get(user=self.user).language, "")


class CatalogueTests(TestCase):
    def catalogues(self):
        root = Path(settings.BASE_DIR) / "locale"
        return sorted(root.glob("*/LC_MESSAGES/django.po"))

    def test_every_declared_language_has_a_catalogue(self):
        import polib

        # English is the source language: it has no catalogue to check.
        declared = {code for code, _ in settings.LANGUAGES} - {"en"}
        found = {path.parent.parent.name for path in self.catalogues()}
        self.assertEqual(declared, declared & found)
        # French is kept whole here; other languages fill in on Codeberg Translate.
        po = polib.pofile(str(Path(settings.BASE_DIR) / "locale/fr/LC_MESSAGES/django.po"))
        self.assertEqual(po.untranslated_entries(), [])
        self.assertEqual(po.fuzzy_entries(), [])

    def test_a_chosen_language_reaches_the_page(self):
        """Selecting French is not being served it: a stale compiled catalogue renders English."""
        user = get_user_model().objects.create_user(
            username="reader", password="pwd", email="r@example.com"
        )
        UserProfile.objects.filter(user=user).update(language="fr")
        self.client.force_login(user)
        body = self.client.get(reverse("settings")).content.decode()
        self.assertIn("Langue", body)
        self.assertNotIn("Follow my browser", body)

    def test_template_is_committed_for_new_languages(self):
        template = Path(settings.BASE_DIR) / "locale" / "django.pot"
        self.assertTrue(template.exists(), "locale/django.pot is missing")
