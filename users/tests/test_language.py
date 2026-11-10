"""How the interface language is chosen, and that the catalogues can serve it."""

from pathlib import Path

from django.conf import settings
from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse

from users.models import UserProfile


class LanguageChoiceTests(TestCase):
    """A stored choice, a cookie, and the browser header, in that order."""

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
        """The whole point of storing one: the header no longer decides."""
        UserProfile.objects.filter(user=self.user).update(language="fr")
        self.client.force_login(self.user)
        response = self.client.get(reverse("settings"), HTTP_ACCEPT_LANGUAGE="en")
        self.assertEqual(response.context["request"].LANGUAGE_CODE, "fr")

    def test_no_stored_choice_leaves_the_browser_deciding(self):
        self.client.force_login(self.user)
        response = self.client.get(reverse("settings"), HTTP_ACCEPT_LANGUAGE="fr")
        self.assertEqual(response.context["request"].LANGUAGE_CODE, "fr")

    def test_a_browser_that_asks_for_nothing_falls_back_to_the_settings(self):
        """The last step of the order, and the only one the server decides.

        Asserted through an override rather than against the shipped value: what
        is being tested is that the chain ends here at all, not which language
        this particular server ends it with.
        """
        self.client.force_login(self.user)
        with override_settings(LANGUAGE_CODE="fr"):
            response = self.client.get(reverse("settings"), HTTP_ACCEPT_LANGUAGE="")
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
        response = self.client.post(reverse("set_language"), {"language": "xx", "next": "/"})
        self.assertEqual(response.status_code, 400)

    def test_next_may_not_leave_this_site(self):
        response = self.client.post(
            reverse("set_language"),
            {"language": "fr", "next": "https://evil.example/"},
        )
        self.assertEqual(response["Location"], "/")

    def test_settings_page_saves_the_language(self):
        self.client.force_login(self.user)
        self.client.post(reverse("settings"), {"tab": "account", "language": "fr"})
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


class CatalogueTests(TestCase):
    """The catalogues themselves, so a release cannot ship a half-translated one."""

    def catalogues(self):
        root = Path(settings.BASE_DIR) / "locale"
        return sorted(root.glob("*/LC_MESSAGES/django.po"))

    def test_every_declared_language_has_a_catalogue(self):
        import polib

        # English is the language the strings are written in, so it has no
        # catalogue of its own to check.
        declared = {code for code, _ in settings.LANGUAGES} - {"en"}
        found = {path.parent.parent.name for path in self.catalogues()}
        self.assertEqual(declared, declared & found)
        for path in self.catalogues():
            po = polib.pofile(str(path))
            with self.subTest(catalogue=path.parent.parent.name):
                self.assertEqual(po.untranslated_entries(), [])
                self.assertEqual(po.fuzzy_entries(), [])

    def test_a_chosen_language_reaches_the_page(self):
        """Selecting French is not the same as being served it.

        Everything upstream can be right while the compiled catalogue is stale or
        missing, and the page then quietly renders in English.
        """
        user = get_user_model().objects.create_user(
            username="reader", password="pwd", email="r@example.com"
        )
        UserProfile.objects.filter(user=user).update(language="fr")
        self.client.force_login(user)
        body = self.client.get(reverse("settings")).content.decode()
        self.assertIn("Langue", body)
        self.assertNotIn("Follow my browser", body)

    def test_template_is_committed_for_new_languages(self):
        """An external translation platform opens a language from this file."""
        template = Path(settings.BASE_DIR) / "locale" / "django.pot"
        self.assertTrue(template.exists(), "locale/django.pot is missing")
