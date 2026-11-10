"""The address an account was made from: kept a year for a judge, shown nowhere."""

from datetime import timedelta
from io import StringIO

from django.contrib.auth import get_user_model
from django.core.management import CommandError, call_command
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from users.models import ORIGIN_KEPT_FOR, AccountOrigin, SignUpRequest
from users.services import accept, ask_to_join, erase_account
from users.services_endings import drop_old_origins
from users.tasks import forget_old_origins

A_PASSPHRASE = "a long enough passphrase"


@override_settings(
    ACTIVITYPUB_ENABLED=True, ACTIVITYPUB_DOMAIN="https://example.com", REGISTRATION_MODE="open"
)
class OriginWrittenAtSignUpTests(TestCase):
    def test_the_address_of_the_sign_up_becomes_the_origin_of_the_account(self):
        self.client.post(
            reverse("register"),
            {
                "username": "bob",
                "email": "bob@example.org",
                "password1": A_PASSPHRASE,
                "password2": A_PASSPHRASE,
                "agree": "on",
            },
            REMOTE_ADDR="203.0.113.7",
        )

        member = get_user_model().objects.get(username="bob")
        origin = AccountOrigin.objects.get()
        self.assertEqual(
            (origin.user_id, origin.username, origin.ip), (member.pk, "bob", "203.0.113.7")
        )
        self.assertFalse(SignUpRequest.objects.exists())

    def test_a_moderator_accepting_a_request_writes_the_origin_the_request_carried(self):
        asked = ask_to_join(
            username="carol",
            email="c@example.org",
            raw_password=A_PASSPHRASE,
            client_ip="2001:db8::1",
        )

        member = accept(asked)

        self.assertEqual(AccountOrigin.objects.get().ip, "2001:db8::1")
        self.assertEqual(AccountOrigin.objects.get().user_id, member.pk)

    def test_an_account_made_by_hand_has_no_origin(self):
        get_user_model().objects.create_user("admin2", password="pwd")

        self.assertFalse(AccountOrigin.objects.exists())

    def test_the_origin_outlives_the_account(self):
        member = accept(
            ask_to_join(
                username="dora",
                email="d@example.org",
                raw_password=A_PASSPHRASE,
                client_ip="198.51.100.2",
            )
        )

        erase_account(member)

        self.assertFalse(get_user_model().objects.filter(username="dora").exists())
        self.assertEqual(AccountOrigin.objects.get().username, "dora")


class OriginKeptAYearTests(TestCase):
    def test_only_what_is_past_its_year_is_deleted(self):
        now = timezone.now()
        old = AccountOrigin.objects.create(
            user_id=1, username="old", created_at=now - ORIGIN_KEPT_FOR - timedelta(days=1)
        )
        AccountOrigin.objects.create(
            user_id=2, username="recent", created_at=now - ORIGIN_KEPT_FOR + timedelta(days=1)
        )

        self.assertEqual(drop_old_origins(now=now), 1)

        self.assertFalse(AccountOrigin.objects.filter(pk=old.pk).exists())
        self.assertEqual(AccountOrigin.objects.get().username, "recent")

    def test_the_task_runs_the_same_sweep(self):
        long_ago = timezone.now() - ORIGIN_KEPT_FOR - timedelta(days=1)
        AccountOrigin.objects.create(user_id=1, username="old", created_at=long_ago)

        self.assertEqual(forget_old_origins(), 1)


class OriginCommandTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        AccountOrigin.objects.create(user_id=7, username="Erin", ip="192.0.2.9")

    def run_command(self, account):
        out = StringIO()
        call_command("account_origin", account, stdout=out)
        return out.getvalue()

    def test_it_prints_the_origin_by_username_or_by_id(self):
        for account in ("erin", "@Erin", "7"):
            with self.subTest(account=account):
                printed = self.run_command(account)

                self.assertIn("Erin (id 7)", printed)
                self.assertIn("192.0.2.9", printed)

    def test_an_account_with_no_origin_is_said_so(self):
        with self.assertRaises(CommandError):
            self.run_command("nobody")
