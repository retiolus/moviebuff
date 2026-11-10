"""What the staff does to a member's account, and the log it leaves."""

from io import StringIO

from django.core.management import CommandError, call_command
from django.test import TestCase
from django.urls import reverse

from moderation.models import Capability, ModerationAction
from users.models import WrongAppCode
from users.tests.test_two_factor import two_factor_on
from users.two_factor import has_two_factor

from .harness import a_member, a_role, staff


class TurningTwoFactorOffTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.member = a_member("alice")
        two_factor_on(cls.member)

    def test_the_command_turns_it_off_and_logs_it(self):
        out = StringIO()

        call_command("disable_two_factor", "@Alice", stdout=out)

        self.assertFalse(has_two_factor(self.member))
        self.assertIn("off for @alice", out.getvalue())
        line = ModerationAction.objects.get()
        self.assertEqual(line.kind, ModerationAction.Kind.TWO_FACTOR_OFF)
        self.assertEqual((line.by, line.target_label), (None, "alice"))
        self.assertEqual(line.data, {"via": "command line"})

    def test_the_log_says_it_came_from_the_command_line(self):
        call_command("disable_two_factor", "alice", stdout=StringIO())
        reader = staff("reader", a_role("Readers", 5, Capability.VIEW_AUDIT_LOG))
        self.client.force_login(reader)

        page = self.client.get(reverse("moderation_log") + "?group=accounts")

        self.assertContains(
            page,
            "Two-step sign-in was turned off for <strong>@alice</strong>, "
            "from the server's command line.",
            html=True,
        )

    def test_turning_it_off_forgets_the_wrong_codes_counted(self):
        WrongAppCode.objects.create(user=self.member)

        call_command("disable_two_factor", "alice", stdout=StringIO())

        self.assertFalse(WrongAppCode.objects.filter(user=self.member).exists())

    def test_an_account_without_it_is_left_alone_and_unlogged(self):
        a_member("bob")
        out = StringIO()

        call_command("disable_two_factor", "bob", stdout=out)

        self.assertIn("had not turned", out.getvalue())
        self.assertFalse(ModerationAction.objects.exists())

    def test_an_unknown_name_is_said_so(self):
        with self.assertRaises(CommandError):
            call_command("disable_two_factor", "nobody", stdout=StringIO())
