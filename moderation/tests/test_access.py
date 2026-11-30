"""Who is let into the moderation area, and what each of them is answered."""

import re

from django.test import TestCase
from django.urls import reverse

from moderation.access import can, capabilities_of, position_of
from moderation.models import Capability

from .harness import a_member, a_role, a_superuser, staff

READ_PAGES = [
    ("moderation_home", [], Capability.VIEW_DASHBOARD),
    ("moderation_figures", [], Capability.VIEW_DASHBOARD),
    ("moderation_health", [], Capability.VIEW_DEVOPS),
    ("moderation_log", [], Capability.VIEW_AUDIT_LOG),
    ("moderation_roles", [], Capability.MANAGE_ROLES),
    ("moderation_role_new", [], Capability.MANAGE_ROLES),
    ("moderation_reports", [], Capability.MANAGE_REPORTS),
    ("moderation_servers", [], Capability.MANAGE_FEDERATION),
]


class WhoGetsInTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.member = a_member("alice")
        cls.root = a_superuser()
        cls.reader = staff("reader", a_role("Readers", 5, Capability.VIEW_AUDIT_LOG))
        cls.role = a_role("Low", 1)
        cls.pages = [(name, args, cap) for name, args, cap in READ_PAGES] + [
            ("moderation_role", [cls.role.pk], Capability.MANAGE_ROLES),
            ("moderation_role_delete", [cls.role.pk], Capability.MANAGE_ROLES),
        ]
        cls.posts = [
            reverse("moderation_role_grant", args=[cls.role.pk]),
            reverse("moderation_role_revoke", args=[cls.role.pk, cls.member.pk]),
        ]

    def test_a_guest_is_told_nothing_is_there(self):
        for name, args, _cap in self.pages:
            with self.subTest(page=name):
                self.assertEqual(self.client.get(reverse(name, args=args)).status_code, 404)
        for url in self.posts:
            with self.subTest(url=url):
                self.assertEqual(self.client.post(url).status_code, 404)
                self.assertEqual(self.client.get(url).status_code, 404)

    def test_a_member_without_a_role_is_told_nothing_is_there(self):
        self.client.force_login(self.member)
        for name, args, _cap in self.pages:
            with self.subTest(page=name):
                self.assertEqual(self.client.get(reverse(name, args=args)).status_code, 404)
        for url in self.posts:
            with self.subTest(url=url):
                self.assertEqual(self.client.post(url).status_code, 404)
                self.assertEqual(self.client.get(url).status_code, 404)

    def test_staff_missing_the_capability_are_refused_in_words(self):
        self.client.force_login(self.reader)
        for name, args, cap in self.pages:
            if cap == Capability.VIEW_AUDIT_LOG or name == "moderation_home":
                continue
            with self.subTest(page=name):
                answer = self.client.get(reverse(name, args=args))
                self.assertEqual(answer.status_code, 403)
                self.assertContains(answer, "<h1", status_code=403)
        for url in self.posts:
            with self.subTest(url=url):
                self.assertEqual(self.client.post(url).status_code, 403)

    def test_a_superuser_opens_every_page(self):
        self.client.force_login(self.root)
        for name, args, _cap in self.pages:
            with self.subTest(page=name):
                self.assertEqual(self.client.get(reverse(name, args=args)).status_code, 200)

    def test_actions_only_answer_a_post(self):
        self.client.force_login(self.root)
        for url in self.posts:
            with self.subTest(url=url):
                self.assertEqual(self.client.get(url).status_code, 405)

    def test_the_way_in_leads_to_the_first_tab_a_role_may_open(self):
        self.client.force_login(self.reader)

        answer = self.client.get(reverse("moderation_home"))

        self.assertRedirects(answer, reverse("moderation_log"))

    def test_a_deactivated_superuser_holds_nothing(self):
        self.root.is_active = False

        self.assertEqual(capabilities_of(self.root), frozenset())
        self.assertEqual(position_of(self.root), 0)


class CapabilitiesTests(TestCase):
    def test_administrator_stands_for_every_capability(self):
        admin = staff("admin", a_role("Admins", 100, Capability.ADMINISTRATOR))

        for capability in Capability.values:
            with self.subTest(capability=capability):
                self.assertTrue(can(admin, capability))

    def test_a_role_grants_what_it_lists_and_nothing_else(self):
        reader = staff("reader", a_role("Readers", 5, Capability.VIEW_AUDIT_LOG))

        self.assertEqual(capabilities_of(reader), frozenset({Capability.VIEW_AUDIT_LOG}))

    def test_a_superuser_outranks_every_role(self):
        self.assertGreater(position_of(a_superuser()), 999)


class WayInTests(TestCase):
    def test_a_role_whose_pages_do_not_exist_yet_is_shown_no_way_in(self):
        mod = staff("mod", a_role("Erasers", 10, Capability.DELETE_USER_DATA))
        self.client.force_login(mod)

        page = self.client.get(reverse("actor", args=["mod"]))

        self.assertNotContains(page, reverse("moderation_home"))

    def test_the_way_in_and_out_are_reached_without_scripting(self):
        """The account menu is a disclosure, so it opens where no script runs."""
        mod = staff("mod", a_role("Readers", 10, Capability.VIEW_AUDIT_LOG))
        self.client.force_login(mod)

        page = self.client.get(reverse("actor", args=["mod"])).content.decode()

        menu = re.search(r'<details class="[^"]*app-account-menu.*?</details>', page, re.DOTALL)
        self.assertIsNotNone(menu)
        self.assertNotIn('data-bs-toggle="dropdown"', page)
        self.assertIn(f'href="{reverse("moderation_home")}">Administration</a>', menu.group(0))
        self.assertIn(f'action="{reverse("logout")}"', menu.group(0))
