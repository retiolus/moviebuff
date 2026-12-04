"""The sign-ups, invitations and settings tabs: who opens them, what they do, what is logged."""

from datetime import timedelta

from django.contrib.auth import get_user_model
from django.contrib.messages import get_messages
from django.core import mail
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from moderation.models import Capability, ModerationAction
from moderation.services.roles import role_delete, role_grant, role_revoke, role_update
from moderation.tests.harness import a_member, a_role, a_superuser, staff
from users.models import EmailDomainBlock, Invite, SignUpRequest, SignUpSettings
from users.selectors_sign_ups import registration_mode
from users.services import ask_to_join, refuse

A_PASSPHRASE = "a long enough passphrase"
Kind = ModerationAction.Kind


def a_request(username="bob", email=None, **extra) -> SignUpRequest:
    return ask_to_join(
        username=username,
        email=email or f"{username}@example.org",
        raw_password=A_PASSPHRASE,
        **extra,
    )


@override_settings(ACTIVITYPUB_ENABLED=True, ACTIVITYPUB_DOMAIN="https://example.com")
class SignUpQueueTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.mod = staff("mod", a_role("Mods", 10, Capability.MANAGE_SIGN_UPS))

    def setUp(self):
        self.client.force_login(self.mod)

    def answer(self, *requests, action, reason=""):
        return self.client.post(
            reverse("moderation_sign_ups_answer"),
            {"ids": [asked.pk for asked in requests], "action": action, "reason": reason},
        )

    def test_the_queue_shows_what_a_moderator_has_to_answer_and_nothing_else(self):
        waiting = a_request("bob")
        refuse(a_request("carol"))
        with override_settings(EMAIL_HOST="smtp.example.org"):
            a_request("dave")

        page = self.client.get(reverse("moderation_sign_ups"))
        refused = self.client.get(reverse("moderation_sign_ups"), {"state": "refused"})

        self.assertEqual([row.pk for row in page.context["rows"]], [waiting.pk])
        self.assertEqual(page.context["awaiting_address"], 1)
        self.assertEqual([row.username for row in refused.context["rows"]], ["carol"])

    def test_a_request_says_whose_sign_up_link_brought_it(self):
        camille = a_member("camille")
        a_request("bob", invited_via=camille)

        page = self.client.get(reverse("moderation_sign_ups"))

        self.assertContains(page, "through @camille's link")

    def test_the_queue_comes_oldest_first_unless_asked_and_an_answer_keeps_the_order(self):
        bob, carol, dave = a_request("bob"), a_request("carol"), a_request("dave")
        for days, asked in enumerate([dave, carol, bob]):
            SignUpRequest.objects.filter(pk=asked.pk).update(
                created_at=timezone.now() - timedelta(days=days)
            )

        def order(**asked):
            page = self.client.get(reverse("moderation_sign_ups"), asked)
            return [row.username for row in page.context["rows"]]

        self.assertEqual(order(), ["bob", "carol", "dave"])
        self.assertEqual(order(sort="newest"), ["dave", "carol", "bob"])
        self.assertEqual(order(sort="nonsense"), ["bob", "carol", "dave"])
        answered = self.client.post(
            reverse("moderation_sign_ups_answer"),
            {"ids": [bob.pk], "action": "drop", "state": "waiting", "sort": "newest"},
        )
        self.assertRedirects(
            answered, f"{reverse('moderation_sign_ups')}?sort=newest", fetch_redirect_response=False
        )

    def test_the_queue_warns_of_an_address_in_use_and_a_provider_blocked_since(self):
        a_member("old", email="Bob@Example.org")
        a_request("bob", email="bob@example.org")
        a_request("carol", email="carol@mx.spam.example")
        EmailDomainBlock.objects.create(domain="spam.example")

        rows = {
            row.username: row
            for row in self.client.get(reverse("moderation_sign_ups")).context["rows"]
        }

        self.assertTrue(rows["bob"].address_in_use)
        self.assertEqual(rows["bob"].blocked_by, "")
        self.assertFalse(rows["carol"].address_in_use)
        self.assertEqual(rows["carol"].blocked_by, "spam.example")

    @override_settings(EMAIL_HOST="smtp.example.org")
    def test_accepting_makes_the_accounts_logs_them_and_writes_to_each(self):
        bob, carol = a_request("bob"), a_request("carol")
        for asked in (bob, carol):
            SignUpRequest.objects.filter(pk=asked.pk).update(confirm_token_hash="")

        with self.captureOnCommitCallbacks(execute=True):
            response = self.answer(bob, carol, action="accept")

        self.assertRedirects(
            response, reverse("moderation_sign_ups"), fetch_redirect_response=False
        )
        self.assertEqual(
            sorted(
                get_user_model().objects.exclude(username="mod").values_list("username", flat=True)
            ),
            ["bob", "carol"],
        )
        lines = ModerationAction.objects.filter(kind=Kind.SIGN_UP_ACCEPTED)
        self.assertEqual(sorted(lines.values_list("target_label", flat=True)), ["bob", "carol"])
        self.assertEqual(
            sorted(sent.to[0] for sent in mail.outbox), ["bob@example.org", "carol@example.org"]
        )

    def test_a_name_taken_since_leaves_its_request_and_makes_the_others(self):
        bob, carol = a_request("bob"), a_request("carol")
        a_member("Bob")

        response = self.answer(bob, carol, action="accept")

        self.assertTrue(get_user_model().objects.filter(username="carol").exists())
        self.assertTrue(SignUpRequest.objects.filter(pk=bob.pk).exists())
        said = [str(message) for message in get_messages(response.wsgi_request)]
        self.assertTrue(any("is taken now" in line for line in said), said)

    @override_settings(EMAIL_HOST="smtp.example.org")
    def test_turning_down_keeps_the_request_tells_the_reason_and_logs_it(self):
        bob = a_request("bob")
        SignUpRequest.objects.filter(pk=bob.pk).update(confirm_token_hash="")

        with self.captureOnCommitCallbacks(execute=True):
            self.answer(bob, action="refuse", reason="We are full.")

        bob.refresh_from_db()
        self.assertIsNotNone(bob.refused_at)
        self.assertEqual(bob.refusal_reason, "We are full.")
        line = ModerationAction.objects.get(kind=Kind.SIGN_UP_REFUSED)
        # The reason is the applicant's for thirty days, not the log's for three years.
        self.assertEqual((line.target_label, line.data), ("bob", {}))
        self.assertIn("We are full.", mail.outbox[0].body)
        self.client.force_login(a_superuser())
        self.assertContains(
            self.client.get(reverse("moderation_log")), "turned down the sign-up of"
        )

    def test_a_request_answered_already_is_not_answered_again(self):
        bob = a_request("bob")
        refuse(bob)

        self.answer(bob, action="accept")
        self.answer(bob, action="refuse", reason="again")

        self.assertFalse(get_user_model().objects.filter(username="bob").exists())
        self.assertFalse(ModerationAction.objects.exists())

    def test_an_answer_that_finds_nothing_left_to_do_says_so(self):
        bob = a_request("bob")
        refuse(bob)

        response = self.answer(bob, action="accept")

        said = [str(message) for message in get_messages(response.wsgi_request)]
        self.assertIn("Those requests were answered already.", said)

    def test_more_requests_than_a_page_are_refused_in_words(self):
        response = self.client.post(
            reverse("moderation_sign_ups_answer"),
            {"ids": [str(n) for n in range(1, 52)], "action": "accept"},
        )

        said = [str(message) for message in get_messages(response.wsgi_request)]
        self.assertTrue(any("at most 50" in line for line in said), said)

    @override_settings(EMAIL_HOST="smtp.example.org")
    def test_a_request_still_waiting_for_its_address_is_listed_and_can_be_deleted(self):
        with self.captureOnCommitCallbacks(execute=True):
            waiting = a_request("bob")
        refused = a_request("carol", email="carol@example.net")
        SignUpRequest.objects.filter(pk=refused.pk).update(confirm_token_hash="")
        refuse(refused)

        listed = self.client.get(reverse("moderation_sign_ups"), {"state": "unconfirmed"})
        with self.captureOnCommitCallbacks(execute=True):
            self.answer(waiting, refused, action="drop")

        self.assertEqual([row.pk for row in listed.context["rows"]], [waiting.pk])
        self.assertFalse(SignUpRequest.objects.exists())
        self.assertEqual(ModerationAction.objects.filter(kind=Kind.SIGN_UP_DROPPED).count(), 2)
        self.assertEqual(len(mail.outbox), 1, "only the link, sent before")

    def test_a_refused_answer_goes_back_to_the_tab_it_came_from(self):
        response = self.client.post(
            reverse("moderation_sign_ups_answer"), {"action": "drop", "state": "refused"}
        )

        self.assertRedirects(
            response,
            reverse("moderation_sign_ups") + "?state=refused",
            fetch_redirect_response=False,
        )

    def test_deleting_what_is_gone_says_it_was_gone(self):
        bob = a_request("bob")
        SignUpRequest.objects.filter(pk=bob.pk).delete()

        response = self.answer(bob, action="drop")

        said = [str(message) for message in get_messages(response.wsgi_request)]
        self.assertIn("Those requests were gone already.", said)

    def test_an_answer_needs_a_request_ticked(self):
        response = self.answer(action="accept")

        self.assertRedirects(
            response, reverse("moderation_sign_ups"), fetch_redirect_response=False
        )
        self.assertFalse(ModerationAction.objects.exists())

    def test_the_waiting_count_on_the_first_tab_is_the_queue_s(self):
        a_request("bob")
        refuse(a_request("carol"))
        self.client.force_login(a_superuser())

        page = self.client.get(reverse("moderation_home"))

        counts = {queue["key"]: queue["count"] for queue in page.context["waiting"]}
        self.assertEqual(counts["sign_ups"], 1)
        self.assertContains(page, reverse("moderation_sign_ups"))


class EmailDomainTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.mod = staff("mod", a_role("Mods", 10, Capability.MANAGE_SIGN_UPS))

    def setUp(self):
        self.client.force_login(self.mod)

    def test_a_provider_is_blocked_however_it_is_typed_and_logged_once(self):
        for typed in ("Spam.Example.", "someone@spam.example", "spam.example"):
            self.client.post(reverse("moderation_email_domains"), {"domain": typed})

        self.assertEqual(
            list(EmailDomainBlock.objects.values_list("domain", flat=True)), ["spam.example"]
        )
        self.assertEqual(ModerationAction.objects.filter(kind=Kind.EMAIL_DOMAIN_BLOCKED).count(), 1)

    def test_what_is_no_domain_is_refused_next_to_its_field(self):
        response = self.client.post(reverse("moderation_email_domains"), {"domain": "not a domain"})

        self.assertEqual(response.status_code, 400)
        self.assertIn("domain", response.context["form"].errors)
        self.assertFalse(EmailDomainBlock.objects.exists())

    def test_a_provider_unblocked_is_logged(self):
        EmailDomainBlock.objects.create(domain="spam.example")

        self.client.post(reverse("moderation_email_domain_remove"), {"domain": "spam.example"})
        self.client.post(reverse("moderation_email_domain_remove"), {"domain": "spam.example"})

        self.assertFalse(EmailDomainBlock.objects.exists())
        self.assertEqual(
            ModerationAction.objects.filter(kind=Kind.EMAIL_DOMAIN_UNBLOCKED).count(), 1
        )


@override_settings(ACTIVITYPUB_DOMAIN="https://example.com")
class InviteTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.inviters = a_role("Inviters", 5, Capability.INVITE_USERS)

    def test_an_inviter_makes_a_link_sees_their_own_and_withdraws_it(self):
        ann = staff("ann", self.inviters)
        other = staff("other", self.inviters)
        Invite.objects.create(code="theirs", created_by=other, created_by_label="other")
        self.client.force_login(ann)

        self.client.post(reverse("moderation_invites"), {"expires_in": "86400", "max_uses": "5"})
        page = self.client.get(reverse("moderation_invites"))

        mine = Invite.objects.get(created_by=ann)
        self.assertEqual(mine.max_uses, 5)
        self.assertAlmostEqual(
            mine.expires_at, timezone.now() + timedelta(days=1), delta=timedelta(minutes=1)
        )
        self.assertEqual([invite.pk for invite in page.context["rows"]], [mine.pk])
        self.assertContains(page, f"https://example.com/invite/{mine.code}/")
        self.client.post(reverse("moderation_invite_withdraw", args=[mine.pk]))
        mine.refresh_from_db()
        self.assertIsNotNone(mine.revoked_at)
        self.assertEqual(
            list(ModerationAction.objects.order_by("pk").values_list("kind", flat=True)),
            [Kind.INVITE_CREATED, Kind.INVITE_REVOKED],
        )

    def test_an_inviter_cannot_withdraw_another_s_invitation(self):
        other = staff("other", self.inviters)
        theirs = Invite.objects.create(code="theirs", created_by=other, created_by_label="other")
        self.client.force_login(staff("ann", self.inviters))

        response = self.client.post(reverse("moderation_invite_withdraw", args=[theirs.pk]))

        self.assertEqual(response.status_code, 404)
        theirs.refresh_from_db()
        self.assertIsNone(theirs.revoked_at)

    def test_whoever_answers_sign_ups_sees_and_withdraws_any_but_makes_none(self):
        other = staff("other", self.inviters)
        theirs = Invite.objects.create(code="theirs", created_by=other, created_by_label="other")
        self.client.force_login(staff("mod", a_role("Mods", 10, Capability.MANAGE_SIGN_UPS)))

        page = self.client.get(reverse("moderation_invites"))
        made = self.client.post(reverse("moderation_invites"), {"expires_in": "", "max_uses": ""})
        self.client.post(reverse("moderation_invite_withdraw", args=[theirs.pk]))

        self.assertEqual([invite.pk for invite in page.context["rows"]], [theirs.pk])
        self.assertIsNone(page.context["form"])
        self.assertEqual(made.status_code, 403)
        theirs.refresh_from_db()
        self.assertIsNotNone(theirs.revoked_at)

    def test_an_invitation_with_no_end_and_no_limit_is_offered(self):
        self.client.force_login(staff("ann", self.inviters))

        self.client.post(reverse("moderation_invites"), {"expires_in": "", "max_uses": ""})

        invite = Invite.objects.get()
        self.assertEqual((invite.expires_at, invite.max_uses), (None, None))


class InvitesFollowRolesTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.boss = staff(
            "boss", a_role("Managers", 50, Capability.MANAGE_ROLES, Capability.INVITE_USERS)
        )
        cls.inviters = a_role("Inviters", 5, Capability.INVITE_USERS)
        cls.ann = staff("ann", cls.inviters)
        cls.invite = Invite.objects.create(code="ann-s", created_by=cls.ann, created_by_label="ann")

    def assert_withdrawn(self):
        self.invite.refresh_from_db()
        self.assertIsNotNone(self.invite.revoked_at)
        line = ModerationAction.objects.get(kind=Kind.INVITE_REVOKED)
        self.assertEqual(line.data, {"why": "role"})

    def test_taking_the_role_away_withdraws_its_holder_s_invitations(self):
        role_revoke(by=self.boss, user=self.ann)

        self.assert_withdrawn()

    def test_a_role_that_no_longer_invites_withdraws_its_holders_invitations(self):
        role_update(by=self.boss, role=self.inviters, name="Inviters", position=5, permissions=[])

        self.assert_withdrawn()

    def test_deleting_the_role_withdraws_its_holders_invitations(self):
        role_delete(by=self.boss, role=self.inviters)

        self.assert_withdrawn()

    def test_a_role_given_in_its_place_that_does_not_invite_withdraws_them(self):
        role_grant(by=self.boss, user=self.ann, role=a_role("Readers", 4, Capability.MANAGE_ROLES))

        self.assert_withdrawn()

    def test_a_role_that_still_invites_leaves_them(self):
        role_grant(by=self.boss, user=self.ann, role=a_role("Also", 4, Capability.INVITE_USERS))

        self.invite.refresh_from_db()
        self.assertIsNone(self.invite.revoked_at)


class SettingsTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.admin = staff("admin", a_role("Admins", 50, Capability.MANAGE_SETTINGS))

    def setUp(self):
        self.client.force_login(self.admin)

    @override_settings(REGISTRATION_MODE="open")
    def test_the_mode_saved_is_the_mode_and_the_change_is_logged(self):
        response = self.client.post(
            reverse("moderation_settings"),
            {
                "mode": "approval",
                "reason_required": "on",
                "closed_message": "Back soon.",
                "guest_recaps": "on",
                "guest_titles": 500,
            },
        )

        self.assertRedirects(
            response, reverse("moderation_settings"), fetch_redirect_response=False
        )
        self.assertEqual(registration_mode(), "approval")
        saved = SignUpSettings.objects.get()
        self.assertEqual((saved.guest_recaps, saved.guest_titles), (True, 500))
        line = ModerationAction.objects.get(kind=Kind.SIGN_UP_SETTINGS_CHANGED)
        self.assertEqual(line.data["mode"], ["", "approval"])
        self.assertIs(line.data["closed_message"], True)
        log = self.client_class()
        log.force_login(a_superuser())
        self.assertContains(log.get(reverse("moderation_log")), "changed how people sign up")

    def test_saving_nothing_new_logs_nothing(self):
        SignUpSettings.objects.create(pk=1, mode="closed")

        self.client.post(reverse("moderation_settings"), {"mode": "closed", "closed_message": ""})

        self.assertFalse(ModerationAction.objects.exists())

    def test_a_mode_that_is_none_is_refused(self):
        response = self.client.post(reverse("moderation_settings"), {"mode": "everyone"})

        self.assertEqual(response.status_code, 400)
        self.assertFalse(SignUpSettings.objects.exists())


class AccessTests(TestCase):
    PAGES = [
        ("moderation_sign_ups", "get"),
        ("moderation_sign_ups_answer", "post"),
        ("moderation_email_domains", "get"),
        ("moderation_email_domain_remove", "post"),
        ("moderation_invites", "get"),
        ("moderation_settings", "get"),
    ]

    def test_a_member_finds_nothing_and_staff_without_the_right_are_told_no(self):
        bystander = staff("bystander", a_role("Readers", 5, Capability.VIEW_AUDIT_LOG))
        for name, method in self.PAGES:
            with self.subTest(page=name):
                self.client.force_login(a_member(f"m-{name}"[:30]))
                self.assertEqual(getattr(self.client, method)(reverse(name)).status_code, 404)
                self.client.force_login(bystander)
                self.assertEqual(getattr(self.client, method)(reverse(name)).status_code, 403)

    def test_the_invitations_tab_shows_to_whoever_invites_or_answers_sign_ups(self):
        for capability in (Capability.INVITE_USERS, Capability.MANAGE_SIGN_UPS):
            with self.subTest(capability=capability):
                self.client.force_login(
                    staff(f"s-{capability}"[:30], a_role(capability, 5, capability))
                )
                page = self.client.get(reverse("moderation_invites"))
                self.assertEqual(page.status_code, 200)
                tabs = [tab["key"] for group in page.context["sections"] for tab in group["tabs"]]
                self.assertIn("invites", tabs)
