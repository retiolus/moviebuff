"""What every page of the area owes its reader, as every other page on the site does."""

import re

from django.test import TestCase
from django.urls import reverse

from moderation.models import Capability, Role
from moviebuff.tests.test_page_chrome import H1, TITLE, words

from .harness import a_role, a_superuser, staff

GROUPS = re.compile(r'<ul class="nav admin-groups[^"]*"[^>]*>(.*?)</ul>', re.DOTALL)
STRIP = re.compile(r'<ul class="nav app-tabs[^"]*" id="tab-strip"[^>]*>(.*?)</ul>', re.DOTALL)
LINK = re.compile(r'<a class="nav-link( active)?" href="([^"]+)"[^>]*>(.*?)</a>', re.DOTALL)


def links(html: str) -> list[tuple[bool, str, str]]:
    """Each link of a strip: whether it is lit, where it goes, what it says."""
    return [(bool(lit), href, words(label)) for lit, href, label in LINK.findall(html)]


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


class AreaGroupsTests(TestCase):
    """The tabs of the area, four groups of them, each group showing its own."""

    @classmethod
    def setUpTestData(cls):
        cls.root = a_superuser()
        cls.root.userprofile.language = "fr"
        cls.root.userprofile.save()

    def read(self, user, name):
        self.client.force_login(user)
        body = self.client.get(reverse(name)).content.decode()
        return links(GROUPS.search(body).group(1)), links(STRIP.search(body).group(1))

    def test_the_area_is_named_administration_with_four_groups(self):
        groups, strip = self.read(self.root, "moderation_log")

        self.assertEqual(
            [(lit, label) for lit, _href, label in groups],
            [(False, "À traiter"), (False, "Comptes"), (False, "Serveur"), (True, "Suivi")],
        )
        self.assertEqual(
            [(lit, label) for lit, _href, label in strip],
            [(False, "Chiffres"), (True, "Journal"), (False, "Santé")],
        )
        page = self.client.get(reverse("moderation_log")).content.decode()
        self.assertEqual(words(H1.search(page).group(1)), "Administration")

    def test_each_group_holds_the_tabs_decided_for_it(self):
        expected = {
            "moderation_home": ["En attente", "Signalements", "Retenus", "Recours", "Inscriptions"],
            "moderation_accounts": ["Comptes", "Serveurs", "Invitations", "Hashtags"],
            "moderation_rules": ["Ce serveur", "Règles", "Annonces", "Rôles", "Réglages"],
            "moderation_health": ["Chiffres", "Journal", "Santé"],
        }
        for name, labels in expected.items():
            with self.subTest(page=name):
                _groups, strip = self.read(self.root, name)
                self.assertEqual([label for _lit, _href, label in strip], labels)

    def test_a_group_opens_its_first_tab_and_hides_what_a_role_cannot_open(self):
        handler = staff(
            "handler",
            a_role("Handlers", 10, Capability.MANAGE_REPORTS, Capability.VIEW_AUDIT_LOG),
        )

        groups, strip = self.read(handler, "moderation_reports")

        self.assertEqual(
            groups,
            [
                (True, reverse("moderation_reports"), "To handle"),
                (False, reverse("moderation_log"), "Monitoring"),
            ],
        )
        self.assertEqual([label for _lit, _href, label in strip], ["Reports", "Held"])
