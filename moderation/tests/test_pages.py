"""What every page of the area owes its reader, as every other page on the site does."""

from django.test import TestCase
from django.urls import reverse

from moderation.models import Role
from moviebuff.tests.test_page_chrome import H1, TITLE, words

from .harness import a_superuser


class AreaChromeTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.root = a_superuser()
        cls.role = Role.objects.create(name="Helpers", position=20)

    def setUp(self):
        self.client.force_login(self.root)

    def pages(self):
        return [
            reverse("moderation_home"),
            reverse("moderation_log"),
            reverse("moderation_roles"),
            reverse("moderation_role_new"),
            reverse("moderation_role", args=[self.role.pk]),
            reverse("moderation_role_delete", args=[self.role.pk]),
            reverse("moderation_reports"),
            reverse("moderation_servers"),
        ]

    def test_every_page_has_one_heading_and_a_titled_tab(self):
        for path in self.pages():
            with self.subTest(path=path):
                body = self.client.get(path).content.decode()
                self.assertEqual(len(H1.findall(body)), 1)
                self.assertTrue(words(TITLE.search(body).group(1)).endswith("· MovieBuff"))

    def test_the_tabbed_pages_mark_their_strip_and_panel_once(self):
        for path in self.pages()[:3]:
            with self.subTest(path=path):
                body = self.client.get(path).content.decode()
                self.assertEqual(body.count('id="tab-strip"'), 1)
                self.assertEqual(body.count('id="tab-panel"'), 1)

    def test_the_log_tab_is_named_as_a_record_in_french(self):
        """The site's other "Log" is the verb on a film's page, which is not this."""
        self.root.userprofile.language = "fr"
        self.root.userprofile.save()

        body = self.client.get(reverse("moderation_log")).content.decode()

        self.assertRegex(body, r"Journal\s*</a>")
        self.assertNotIn("Journaliser", body)
