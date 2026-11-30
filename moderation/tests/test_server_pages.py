"""Rules, the About page and its companions: writing them, and reading them."""

from django.template.loader import render_to_string
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from moderation.models import Capability, InstanceInfo, ModerationAction, ServerRule
from moderation.services.instance import (
    instance_update,
    rule_create,
    rule_move,
    rule_retire,
    rule_update,
)
from moderation.templatetags.moderation_text import structured

from .harness import a_member, a_role, a_superuser, staff


class RulesTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.writer = staff("writer", a_role("Writers", 10, Capability.MANAGE_RULES))

    def setUp(self):
        self.client.force_login(self.writer)

    def test_a_rule_is_added_at_the_end_and_logged(self):
        rule_create(by=self.writer, text="Be kind")

        answer = self.client.post(
            reverse("moderation_rules"),
            {"text": "No spoilers"},
        )

        self.assertRedirects(answer, reverse("moderation_rules"))
        self.assertEqual(
            [r.text for r in ServerRule.objects.order_by("position")], ["Be kind", "No spoilers"]
        )
        self.assertEqual(
            ModerationAction.objects.filter(kind=ModerationAction.Kind.RULE_CREATED).count(), 2
        )

    def test_a_rule_needs_a_wording(self):
        answer = self.client.post(reverse("moderation_rules"), {"text": " "})

        self.assertEqual(answer.status_code, 400)
        self.assertIn("text", answer.context["form"].errors)
        self.assertFalse(ServerRule.objects.exists())

    def test_a_rule_reads_as_written_whatever_the_reader_s_language(self):
        rule_create(by=self.writer, text="Soyez aimables")

        page = self.client.get(reverse("about"), HTTP_ACCEPT_LANGUAGE="en")

        self.assertContains(page, "Soyez aimables")

    def test_rules_move_and_reword(self):
        first = rule_create(by=self.writer, text="One")
        second = rule_create(by=self.writer, text="Two")

        self.client.post(reverse("moderation_rule_move", args=[second.pk]), {"direction": "up"})
        rule_update(by=self.writer, rule=first, text="One, reworded")

        self.assertEqual(
            [r.text for r in ServerRule.objects.order_by("position")], ["Two", "One, reworded"]
        )
        self.assertFalse(rule_move(by=self.writer, rule=second, up=True))

    def test_a_retired_rule_leaves_the_list_and_stays_readable(self):
        rule = rule_create(by=self.writer, text="Old rule")

        asked = self.client.get(reverse("moderation_rule_retire", args=[rule.pk]))
        self.client.post(reverse("moderation_rule_retire", args=[rule.pk]))

        self.assertContains(asked, "Old rule")
        rule.refresh_from_db()
        self.assertIsNotNone(rule.retired_at)
        self.assertNotContains(self.client.get(reverse("about")), "Old rule")
        self.assertFalse(rule_retire(by=self.writer, rule=rule))

    def test_somebody_without_the_capability_is_refused(self):
        reader = staff("reader", a_role("Readers", 5, Capability.VIEW_AUDIT_LOG))
        self.client.force_login(reader)

        for url in (reverse("moderation_rules"), reverse("moderation_about")):
            with self.subTest(url=url):
                self.assertEqual(self.client.get(url).status_code, 403)


class AboutTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.root = a_superuser()

    def setUp(self):
        self.client.force_login(self.root)

    def test_an_empty_server_says_what_it_has_not_published(self):
        self.client.logout()

        pages = {
            "about": "has not published a contact address",
            "about_terms": "has not published terms of service",
            "about_privacy": "has not published a privacy policy",
            "about_legal": "has not published its legal notice",
        }
        for name, said in pages.items():
            with self.subTest(page=name):
                self.assertContains(self.client.get(reverse(name)), said)

    def test_what_is_written_is_published_and_dated(self):
        self.client.post(
            reverse("moderation_about"),
            {
                "description": "A server for film lovers.",
                "contact_email": "team@example.com",
                "host": "Hetzner Online GmbH",
                "terms": "Be nice.",
                "privacy": "Nous gardons peu.",
            },
        )

        info = InstanceInfo.objects.get()
        self.assertEqual(info.terms_updated_on, timezone.localdate())
        self.assertEqual(info.privacy_updated_on, timezone.localdate())
        self.assertContains(self.client.get(reverse("about")), "team@example.com")
        self.assertContains(self.client.get(reverse("about_legal")), "Hetzner Online GmbH")
        self.assertContains(self.client.get(reverse("about_terms")), "Be nice.")
        self.assertContains(self.client.get(reverse("about_privacy")), "Nous gardons peu.")
        line = ModerationAction.objects.get(kind=ModerationAction.Kind.INSTANCE_CHANGED)
        self.assertIn("terms", line.data["fields"])

    def test_saving_unchanged_terms_keeps_their_date(self):
        info = instance_update(by=self.root, terms="Be nice.")
        InstanceInfo.objects.filter(pk=info.pk).update(terms_updated_on="2026-01-01")

        instance_update(by=self.root, terms="Be nice.", contact_email="a@example.com")

        self.assertEqual(str(InstanceInfo.objects.get().terms_updated_on), "2026-01-01")

    def test_what_staff_type_is_escaped(self):
        instance_update(by=self.root, description="<script>alert(1)</script>")

        page = self.client.get(reverse("about"))

        self.assertNotContains(page, "<script>alert(1)</script>")
        self.assertContains(page, "&lt;script&gt;")

    def test_the_privacy_draft_fills_the_form_in_the_page_s_language_and_saves_nothing(self):
        for language, placeholder in (("en", "[contact address]"), ("fr", "[adresse de contact]")):
            with self.subTest(language=language):
                answer = self.client.get(
                    reverse("moderation_about") + "?privacy=draft",
                    HTTP_ACCEPT_LANGUAGE=language,
                )

                draft = answer.context["form"].initial["privacy"]
                self.assertIn(placeholder, draft)
                self.assertFalse(draft.startswith("{%"))
        self.assertFalse(InstanceInfo.objects.exists())

    def test_the_contact_account_is_linked_when_it_exists(self):
        a_member("helen")
        instance_update(by=self.root, contact_username="@Helen")

        page = self.client.get(reverse("about"))

        self.assertContains(page, reverse("actor", args=["helen"]))

    def test_the_way_in_lists_what_is_left_to_set_up(self):
        page = self.client.get(reverse("moderation_home"))

        self.assertEqual(
            page.context["missing"], ["rules", "contact", "host", "terms", "privacy", "mail"]
        )
        rule_create(by=self.root, text="Be kind")
        instance_update(
            by=self.root,
            contact_email="a@example.com",
            host="Host",
            terms="T",
            privacy="P",
        )
        with override_settings(EMAIL_HOST="smtp.example.org"):
            self.assertEqual(self.client.get(reverse("moderation_home")).context["missing"], [])

    def test_every_page_links_to_the_public_ones(self):
        page = self.client.get(reverse("search"))

        for name in ("about", "about_terms", "about_privacy", "about_legal"):
            with self.subTest(page=name):
                self.assertContains(page, f'href="{reverse(name)}"')

    def test_every_page_credits_tmdb_as_its_terms_require(self):
        page = self.client.get(reverse("search"))

        self.assertContains(page, "not endorsed or certified by TMDB")

    def test_an_address_for_the_authorities_alone_is_still_published(self):
        instance_update(by=self.root, authorities_email="police@example.org")

        page = self.client.get(reverse("about"))

        self.assertContains(page, "police@example.org")
        self.assertNotContains(page, "has not published a contact address")

    def test_no_contact_address_means_no_promise_to_write_to_one(self):
        instance_update(by=self.root, contact_username="helen")

        page = self.client.get(reverse("about"))

        self.assertNotContains(page, "write to the contact address above")
        self.assertContains(page, "has not yet published an address where somebody")


class StructuredTextTests(SimpleTestCase):
    def test_the_privacy_draft_is_drawn_with_its_headings_and_lists(self):
        draft = render_to_string("moderation/privacy_draft.en.txt")

        drawn = structured(draft)

        self.assertIn('<h2 class="h5 mt-4">Who is responsible</h2>', drawn)
        self.assertIn("<ul><li>Your account:", drawn)
        self.assertGreaterEqual(drawn.count("<h2"), 7)

    def test_both_drafts_say_what_is_kept_about_a_sign_up_and_a_decision(self):
        for language, address, decisions in (
            ("en", "the address the request came from", "Decisions about a member"),
            ("fr", "l'adresse d'où la demande est venue", "Les décisions prises au sujet"),
        ):
            with self.subTest(language=language):
                draft = render_to_string(f"moderation/privacy_draft.{language}.txt")

                self.assertIn(address, draft)
                self.assertIn(decisions, draft)

    def test_nothing_typed_becomes_markup_but_links(self):
        drawn = structured("Title\n- <b>bold</b> https://example.org\n\n<script>x</script>")

        self.assertNotIn("<b>", drawn)
        self.assertNotIn("<script>", drawn)
        self.assertIn('<a href="https://example.org" rel="nofollow">', drawn)
