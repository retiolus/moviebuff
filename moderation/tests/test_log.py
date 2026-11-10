"""The moderation log: how it reads, how it narrows, and what it forgets."""

from datetime import timedelta

from django.conf import settings
from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from moderation.models import AccountDecision, Capability, DecisionKind, ModerationAction
from moderation.services.log import anonymise_old_actions, record
from moderation.services.roles import role_create, role_grant

from .harness import a_member, a_role, a_role_manager, staff


class LogPageTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.reader = staff("reader", a_role("Readers", 60, Capability.VIEW_AUDIT_LOG))
        cls.boss = a_role_manager(position=50)

    def setUp(self):
        self.client.force_login(self.reader)

    def test_a_line_says_who_did_what_to_whom(self):
        helpers = role_create(by=self.boss, name="Helpers", position=20, permissions=[])
        role_grant(by=self.boss, user=a_member("carol"), role=helpers)

        page = self.client.get(reverse("moderation_log"))

        self.assertContains(
            page, "<strong>@boss</strong> made the role <strong>Helpers</strong>.", html=True
        )
        self.assertContains(
            page,
            "<strong>@boss</strong> gave <strong>@carol</strong> the role "
            "<strong>Helpers</strong>.",
            html=True,
        )

    def test_names_typed_by_somebody_are_escaped(self):
        role_create(by=self.boss, name="<script>x</script>", position=20, permissions=[])

        page = self.client.get(reverse("moderation_log"))

        self.assertNotContains(page, "<script>x</script>")
        self.assertContains(page, "&lt;script&gt;x&lt;/script&gt;")

    def test_a_change_is_spelled_out(self):
        role = a_role("Helpers", 20)
        record(
            by=self.boss,
            kind=ModerationAction.Kind.ROLE_CHANGED,
            target_label="Helpers",
            target_ref=f"role:{role.pk}",
            data={"position": [20, 30], "permissions": [[], ["manage_reports"]]},
        )

        page = self.client.get(reverse("moderation_log"))

        self.assertContains(page, "Rank: 20 → 30")
        self.assertContains(page, "Permissions given: Handle reports")

    def test_the_log_narrows_to_an_author(self):
        role_create(by=self.boss, name="Helpers", position=20, permissions=[])
        other = a_role_manager("other", position=40)
        role_create(by=other, name="Others", position=10, permissions=[])

        page = self.client.get(reverse("moderation_log") + "?by=@other")

        self.assertEqual([line.target_label for line in page.context["lines"]], ["Others"])

    def test_a_name_holding_a_nul_is_no_name(self):
        answer = self.client.get(reverse("moderation_log") + "?by=a%00b")

        self.assertEqual(answer.status_code, 200)
        self.assertEqual(answer.context["by"], "ab")

    def test_an_unknown_group_shows_everything(self):
        role_create(by=self.boss, name="Helpers", position=20, permissions=[])

        page = self.client.get(reverse("moderation_log") + "?group=nonsense")

        self.assertEqual(len(page.context["lines"]), 1)

    def test_reading_the_log_costs_the_same_however_long_it_is(self):
        for n in range(3):
            role_create(by=self.boss, name=f"R{n}", position=10 + n, permissions=[])
        self.client.get(reverse("moderation_log"))
        with CaptureQueriesContext(connection) as few:
            self.client.get(reverse("moderation_log"))
        for n in range(3, 30):
            role_create(by=self.boss, name=f"R{n}", position=10 + n, permissions=[])
        with CaptureQueriesContext(connection) as many:
            self.client.get(reverse("moderation_log"))

        self.assertEqual(len(many), len(few))

    def test_the_next_screenful_comes_as_rows(self):
        for n in range(55):
            record(by=self.boss, kind=ModerationAction.Kind.ROLE_CREATED, target_label=f"R{n}")

        first = self.client.get(reverse("moderation_log"))
        rest = self.client.get(first.context["next_page_url"], HTTP_HX_REQUEST="true")

        self.assertEqual(len(first.context["lines"]), 50)
        self.assertEqual(len(rest.context["lines"]), 5)
        self.assertNotContains(rest, "<h1")


class EveryKindReadsTests(TestCase):
    """Each kind of line has its sentence: a kind added without one shows an empty line."""

    def test_every_kind_of_line_says_something(self):
        reader = staff("reader", a_role("Readers", 60, Capability.VIEW_AUDIT_LOG))
        self.client.force_login(reader)

        for kind in ModerationAction.Kind.values:
            with self.subTest(kind=kind):
                ModerationAction.objects.all().delete()
                record(by=reader, kind=kind, target_label="Target")

                page = self.client.get(reverse("moderation_log")).content.decode()

                sentence = page.split('<li class="mod-log-line">', 1)[1].split("</li>", 1)[0]
                said = sentence.split('<p class="mb-0">', 1)[1].split("</p>", 1)[0]
                self.assertIn("<strong>", said)

    def test_a_rule_reworded_and_the_about_page_changed_are_spelled_out(self):
        reader = staff("reader", a_role("Readers", 60, Capability.VIEW_AUDIT_LOG))
        self.client.force_login(reader)
        record(
            by=reader,
            kind=ModerationAction.Kind.RULE_CHANGED,
            target_label="Be kind",
            data={"before": "Be nice"},
        )
        record(
            by=reader,
            kind=ModerationAction.Kind.INSTANCE_CHANGED,
            target_label="about",
            data={"fields": ["contact_email", "terms"]},
        )

        page = self.client.get(reverse("moderation_log") + "?group=server")

        self.assertContains(
            page, "<strong>@reader</strong> reworded the rule <strong>Be kind</strong>.", html=True
        )
        self.assertContains(page, "Before: Be nice")
        self.assertContains(page, "Changed: Contact address, Terms of service")


class HeldGroupTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.reader = staff("reader", a_role("Readers", 60, Capability.VIEW_AUDIT_LOG))
        for kind in (
            ModerationAction.Kind.MENTION_RELEASED,
            ModerationAction.Kind.HASHTAG_HIDDEN,
            ModerationAction.Kind.REPORT_CLOSED,
            ModerationAction.Kind.RULE_CHANGED,
        ):
            record(by=cls.reader, kind=kind, target_label=kind.value)

    def setUp(self):
        self.client.force_login(self.reader)

    def kinds(self, group):
        page = self.client.get(reverse("moderation_log"), {"group": group})
        return sorted(line.kind for line in page.context["lines"])

    def test_held_mentions_and_hashtags_have_a_group_of_their_own(self):
        self.assertEqual(self.kinds("held"), ["hashtag.hidden", "mention.released"])

    def test_the_older_groups_keep_their_meaning(self):
        self.assertEqual(self.kinds("reports"), ["report.closed"])
        self.assertEqual(self.kinds("server"), ["rule.changed"])

    def test_the_filter_offers_the_group(self):
        page = self.client.get(reverse("moderation_log"))

        self.assertContains(
            page, '<option value="held">Held mentions and hashtags</option>', html=True
        )

    def test_a_held_line_says_how_many_deliveries_it_covered(self):
        record(
            by=self.reader,
            kind=ModerationAction.Kind.MENTION_REJECTED,
            target_label="spam",
            data={"rows": 3},
        )

        self.assertContains(
            self.client.get(reverse("moderation_log"), {"group": "held"}), "3 deliveries"
        )


class RetentionTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.boss = a_role_manager()
        cls.old = record(
            by=cls.boss,
            kind=ModerationAction.Kind.ROLE_GRANTED,
            target_label="carol",
            target_ref="user:9",
            data={"role": "Helpers"},
        )
        ModerationAction.objects.filter(pk=cls.old.pk).update(
            created_at=timezone.now() - timedelta(days=3 * 365 + 1)
        )
        cls.recent = record(
            by=cls.boss, kind=ModerationAction.Kind.ROLE_REVOKED, target_label="dave"
        )

    def test_old_lines_keep_what_and_when_and_forget_who(self):
        self.assertEqual(anonymise_old_actions(), 1)

        self.old.refresh_from_db()
        self.assertEqual(
            (
                self.old.by,
                self.old.by_label,
                self.old.target_label,
                self.old.target_ref,
                self.old.data,
            ),
            (None, "", "", "", {}),
        )
        self.assertEqual(self.old.kind, ModerationAction.Kind.ROLE_GRANTED)
        self.recent.refresh_from_db()
        self.assertEqual(self.recent.target_label, "dave")

    def test_old_decisions_keep_what_and_when_and_forget_the_rest(self):
        member = a_member("carol")
        old = AccountDecision.objects.create(
            member=member,
            username="carol",
            kind=DecisionKind.SUSPEND,
            reason="Spam.",
            rules=[{"id": 1, "text": "Be kind"}],
            entry={"kind": "film", "title": "Dune"},
            by=self.boss,
            by_label="boss",
            ends_at=timezone.now(),
        )
        AccountDecision.objects.filter(pk=old.pk).update(
            created_at=timezone.now() - timedelta(days=3 * 365 + 1)
        )
        recent = AccountDecision.objects.create(
            member=member, username="carol", kind=DecisionKind.WARN, reason="Careful."
        )

        anonymise_old_actions()

        old.refresh_from_db()
        self.assertEqual(
            (old.member, old.username, old.by, old.by_label, old.reason, old.rules, old.entry),
            (None, "", None, "", "", [], {}),
        )
        self.assertEqual((old.kind, old.ends_at is not None), (DecisionKind.SUSPEND, True))
        recent.refresh_from_db()
        self.assertEqual((recent.member, recent.reason), (member, "Careful."))
        self.assertEqual(anonymise_old_actions(), 0)

    def test_a_line_already_stripped_is_not_counted_again(self):
        anonymise_old_actions()

        self.assertEqual(anonymise_old_actions(), 0)

    @override_settings(MODERATION_LOG_RETENTION_DAYS=0)
    def test_the_retention_is_a_setting_read_when_it_runs(self):
        self.assertEqual(anonymise_old_actions(now=timezone.now() + timedelta(seconds=1)), 2)

    def test_a_stripped_line_still_reads(self):
        anonymise_old_actions()
        reader = staff("reader", a_role("Readers", 60, Capability.VIEW_AUDIT_LOG))
        self.client.force_login(reader)

        page = self.client.get(reverse("moderation_log"))

        self.assertContains(
            page,
            "<strong>somebody</strong> gave <strong>somebody</strong> a role.",
            html=True,
        )

    def test_the_sweep_runs_every_night(self):
        entry = settings.CELERY_BEAT_SCHEDULE["anonymise-moderation-log"]

        self.assertEqual(entry["task"], "moderation.tasks.anonymise_old_moderation_log")
