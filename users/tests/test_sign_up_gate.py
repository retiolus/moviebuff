"""Who may sign up and how: the confirmed address, invitations, blocked providers, the mode."""

import re
from datetime import timedelta
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core import mail
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from movies.models import Movie, Watched
from users.invitations import via_token
from users.models import (
    CONFIRM_WITHIN,
    REFUSAL_SHOWN_FOR,
    EmailDomainBlock,
    Invite,
    Restriction,
    SignUpRequest,
    SignUpSettings,
)
from users.selectors_sign_ups import (
    blocked_email_domain,
    registration_mode,
    usable_invite,
    waiting_for_moderators,
)
from users.services import (
    InviteSpent,
    accept,
    ask_to_join,
    confirm_address,
    drop,
    expire_sign_ups,
    refuse,
)
from users.services_restrictions import restrict
from users.views_sign_up import LINKS_PER_HOUR, LINKS_TO_AN_ADDRESS_PER_HOUR, PENDING

A_PASSPHRASE = "a long enough passphrase"
MAILS = override_settings(EMAIL_HOST="smtp.example.org")


def asking(client, username="bob", *, email="bob@example.org", query="", headers=None, **extra):
    return client.post(
        reverse("register") + query,
        {
            "username": username,
            "email": email,
            "password1": A_PASSPHRASE,
            "password2": A_PASSPHRASE,
            "agree": "on",
            **extra,
        },
        headers=headers,
    )


def the_link() -> str:
    return re.search(r"https?://[^/\s]+(/register/confirm/[^\s]+)", mail.outbox[-1].body).group(1)


def an_invite(by=None, **fields) -> Invite:
    by = by or get_user_model().objects.create_user("inviter", password="pwd")
    return Invite.objects.create(
        code=fields.pop("code", "c0de"), created_by=by, created_by_label=by.username, **fields
    )


@override_settings(ACTIVITYPUB_ENABLED=True, ACTIVITYPUB_DOMAIN="https://example.com")
class ConfirmingTheAddressTests(TestCase):
    @MAILS
    @override_settings(REGISTRATION_MODE="open")
    def test_an_open_server_makes_the_account_only_once_the_address_is_confirmed(self):
        with self.captureOnCommitCallbacks(execute=True):
            response = asking(self.client)

        self.assertRedirects(response, reverse("sign_up_sent"), fetch_redirect_response=False)
        self.assertFalse(get_user_model().objects.exists())
        (sent,) = mail.outbox
        self.assertEqual(sent.to, ["bob@example.org"])
        stored = SignUpRequest.objects.get()
        self.assertNotIn(stored.confirm_token_hash, sent.body)

        opened = self.client.get(the_link())
        self.assertContains(opened, "Confirm my address")
        self.assertTrue(SignUpRequest.objects.get().awaits_address, "opening the link confirmed")

        confirmed = self.client.post(the_link())

        self.assertRedirects(confirmed, reverse("login"), fetch_redirect_response=False)
        self.assertFalse(SignUpRequest.objects.exists())
        self.assertTrue(self.client.login(username="bob", password=A_PASSPHRASE))

    @MAILS
    @override_settings(REGISTRATION_MODE="approval")
    def test_a_request_reaches_the_moderators_once_its_address_is_confirmed(self):
        with self.captureOnCommitCallbacks(execute=True):
            asking(self.client)
        self.assertFalse(waiting_for_moderators().exists())

        self.client.post(the_link())

        asked = waiting_for_moderators().get()
        self.assertIsNotNone(asked.email_confirmed_at)
        self.assertFalse(get_user_model().objects.exists())

    @override_settings(REGISTRATION_MODE="approval")
    def test_without_e_mail_a_request_goes_straight_to_the_moderators(self):
        asking(self.client)

        asked = waiting_for_moderators().get()
        self.assertIsNone(asked.email_confirmed_at)
        self.assertEqual(mail.outbox, [])

    @MAILS
    def test_a_link_that_ran_out_confirms_nothing_and_its_name_is_freed(self):
        with self.captureOnCommitCallbacks(execute=True):
            ask_to_join(username="bob", email="b@example.org", raw_password=A_PASSPHRASE)
        link = the_link()
        SignUpRequest.objects.update(
            confirm_sent_at=timezone.now() - CONFIRM_WITHIN - timedelta(minutes=1)
        )

        self.assertEqual(self.client.post(link).status_code, 404)
        self.assertEqual(self.client.get(link).status_code, 404)
        self.assertEqual(expire_sign_ups(), 1)
        self.assertFalse(SignUpRequest.objects.exists())

    def test_a_link_that_is_not_one_confirms_nothing(self):
        ask_to_join(username="bob", email="b@example.org", raw_password=A_PASSPHRASE)

        self.assertIsNone(confirm_address(""))
        self.assertIsNone(confirm_address("made-up"))
        self.assertEqual(
            self.client.post(reverse("sign_up_confirm", args=["made-up"])).status_code, 404
        )

    @MAILS
    def test_a_new_link_voids_the_one_before(self):
        with self.captureOnCommitCallbacks(execute=True):
            asking(self.client)
        first = the_link()

        with self.captureOnCommitCallbacks(execute=True):
            self.client.post(reverse("sign_up_send_again"))
        second = the_link()

        self.assertNotEqual(first, second)
        self.assertEqual(self.client.post(first).status_code, 404)
        self.assertEqual(self.client.post(second).status_code, 302)

    @MAILS
    def test_a_link_is_sent_again_only_so_many_times_in_an_hour(self):
        with self.captureOnCommitCallbacks(execute=True):
            asking(self.client)
            for _ in range(LINKS_PER_HOUR + 2):
                self.client.post(reverse("sign_up_send_again"))

        self.assertEqual(len(mail.outbox), min(1 + LINKS_PER_HOUR, LINKS_TO_AN_ADDRESS_PER_HOUR))

    @MAILS
    def test_another_browser_cannot_have_the_link_sent_anywhere(self):
        with self.captureOnCommitCallbacks(execute=True):
            asking(self.client)
        stranger = self.client_class()

        with self.captureOnCommitCallbacks(execute=True):
            response = stranger.post(reverse("sign_up_send_again"))

        self.assertRedirects(response, reverse("login"), fetch_redirect_response=False)
        self.assertEqual(len(mail.outbox), 1)

    @MAILS
    def test_signing_in_before_confirming_offers_the_link_again_to_the_applicant_alone(self):
        with self.captureOnCommitCallbacks(execute=True):
            ask_to_join(username="bob", email="b@example.org", raw_password=A_PASSPHRASE)

        right = self.client.post(reverse("login"), {"username": "bob", "password": A_PASSPHRASE})
        wrong = self.client_class().post(
            reverse("login"), {"username": "bob", "password": "not it"}
        )

        self.assertContains(right, "Confirm your e-mail address first")
        self.assertContains(right, reverse("sign_up_send_again"))
        self.assertNotContains(wrong, "Confirm your e-mail address first")
        self.assertNotContains(wrong, reverse("sign_up_send_again"))
        with self.captureOnCommitCallbacks(execute=True):
            self.client.post(reverse("sign_up_send_again"))
        self.assertEqual(len(mail.outbox), 2)

    @MAILS
    def test_the_link_is_written_in_the_language_the_form_was_read_in(self):
        with self.captureOnCommitCallbacks(execute=True):
            asking(self.client, headers={"accept-language": "fr"})

        self.assertIn("Confirmez", mail.outbox[0].subject)


@override_settings(ACTIVITYPUB_ENABLED=True, ACTIVITYPUB_DOMAIN="https://example.com")
class TurnedDownTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.asked = ask_to_join(username="bob", email="b@example.org", raw_password=A_PASSPHRASE)

    def test_the_applicant_learns_when_and_why_by_signing_in(self):
        refuse(self.asked, reason="We are full for now.")

        right = self.client.post(reverse("login"), {"username": "bob", "password": A_PASSPHRASE})
        wrong = self.client.post(reverse("login"), {"username": "bob", "password": "not it"})

        self.assertContains(right, "turned your request down")
        self.assertContains(right, "We are full for now.")
        self.assertNotContains(wrong, "We are full")

    def test_a_turned_down_name_is_held_until_its_refusal_has_been_told(self):
        refuse(self.asked)
        self.assertFalse(
            self.client.post(
                reverse("register"),
                {
                    "username": "bob",
                    "email": "x@example.org",
                    "password1": A_PASSPHRASE,
                    "password2": A_PASSPHRASE,
                    "agree": "on",
                },
            )
            .context["form"]
            .is_valid()
        )
        SignUpRequest.objects.update(
            refused_at=timezone.now() - REFUSAL_SHOWN_FOR - timedelta(minutes=1)
        )

        right = self.client.post(reverse("login"), {"username": "bob", "password": A_PASSPHRASE})
        self.assertNotContains(right, "turned your request down")
        self.assertEqual(expire_sign_ups(), 1)

    def test_what_was_turned_down_is_not_made_after_all(self):
        refuse(self.asked)

        self.assertIsNone(accept(self.asked))
        self.assertFalse(refuse(self.asked, reason="twice"))
        self.assertFalse(get_user_model().objects.exists())

    def test_a_request_still_waiting_for_its_address_is_neither_made_nor_turned_down(self):
        with MAILS:
            waiting = ask_to_join(username="carol", email="c@example.org", raw_password="pw-pw-pw")

        self.assertIsNone(accept(waiting))
        self.assertFalse(refuse(waiting))

    def test_only_a_turned_down_request_carries_a_reason(self):
        with self.assertRaises(IntegrityError), transaction.atomic():
            SignUpRequest.objects.filter(pk=self.asked.pk).update(refusal_reason="no")

    @MAILS
    def test_the_applicant_is_written_to_with_the_reason(self):
        with self.captureOnCommitCallbacks(execute=True):
            refuse(self.asked, reason="We are full for now.")

        (sent,) = mail.outbox
        self.assertEqual(sent.to, ["b@example.org"])
        self.assertIn("We are full for now.", sent.body)


@override_settings(ACTIVITYPUB_ENABLED=True, ACTIVITYPUB_DOMAIN="https://example.com")
class InvitationTests(TestCase):
    @override_settings(REGISTRATION_MODE="closed")
    def test_an_invitation_opens_a_closed_server_and_makes_the_account_at_once(self):
        invite = an_invite(max_uses=2)

        page = self.client.get(reverse("invite", args=[invite.code]), follow=True)
        response = asking(self.client, query=f"?invite={invite.code}", invite=invite.code)

        self.assertContains(page, 'name="password1"')
        self.assertContains(page, "invited by inviter")
        self.assertRedirects(response, reverse("login"), fetch_redirect_response=False)
        member = get_user_model().objects.get(username="bob")
        self.assertEqual(member.userprofile.invited_by.username, "inviter")
        invite.refresh_from_db()
        self.assertEqual(invite.uses, 1)

    @override_settings(REGISTRATION_MODE="approval")
    def test_an_invitation_needs_no_moderator(self):
        invite = an_invite()

        asking(self.client, invite=invite.code)

        self.assertTrue(get_user_model().objects.filter(username="bob").exists())
        self.assertFalse(waiting_for_moderators().exists())

    @MAILS
    @override_settings(REGISTRATION_MODE="approval")
    def test_an_invited_address_is_still_confirmed_then_the_account_made(self):
        invite = an_invite()

        with self.captureOnCommitCallbacks(execute=True):
            asking(self.client, invite=invite.code)
        self.assertFalse(get_user_model().objects.filter(username="bob").exists())
        self.client.post(the_link())

        self.assertTrue(get_user_model().objects.filter(username="bob").exists())

    @override_settings(REGISTRATION_MODE="closed")
    def test_an_invitation_used_up_withdrawn_or_expired_opens_nothing(self):
        inviter = get_user_model().objects.create_user("inviter", password="pwd")
        spent = an_invite(inviter, code="spent", max_uses=1, uses=1)
        withdrawn = an_invite(inviter, code="gone", revoked_at=timezone.now())
        expired = an_invite(inviter, code="old", expires_at=timezone.now() - timedelta(seconds=1))

        for invite in (spent, withdrawn, expired):
            with self.subTest(invite=invite.code):
                page = self.client.get(reverse("register"), {"invite": invite.code})
                asking(self.client, invite=invite.code)
                self.assertContains(page, "can no longer be used")
                self.assertNotContains(page, 'name="password1"')
        self.assertFalse(SignUpRequest.objects.exists())
        self.assertFalse(get_user_model().objects.exclude(username="inviter").exists())

    @override_settings(REGISTRATION_MODE="closed")
    def test_the_invitation_of_a_frozen_or_suspended_member_opens_nothing(self):
        for restriction in (Restriction.FROZEN, Restriction.SUSPENDED):
            with self.subTest(restriction=restriction):
                maker = get_user_model().objects.create_user(f"maker-{restriction}", password="pwd")
                invite = an_invite(maker, code=f"c-{restriction}")
                restrict(maker, restriction=restriction)

                page = self.client.get(reverse("register"), {"invite": invite.code})
                with self.assertRaises(InviteSpent):
                    ask_to_join(
                        username="bob", email="b@example.org", raw_password="pw", invite=invite
                    )

                self.assertContains(page, "can no longer be used")

    @override_settings(REGISTRATION_MODE="closed")
    def test_a_limited_member_s_invitation_still_works(self):
        invite = an_invite()
        restrict(invite.created_by, restriction=Restriction.LIMITED)

        self.assertEqual(usable_invite(invite.code), invite)

    @MAILS
    def test_an_inviter_held_back_before_the_address_is_confirmed_leaves_it_to_moderators(self):
        invite = an_invite()
        with self.captureOnCommitCallbacks(execute=True):
            ask_to_join(username="bob", email="b@example.org", raw_password="pw", invite=invite)
        restrict(invite.created_by, restriction=Restriction.SUSPENDED)

        self.client.post(the_link())

        self.assertFalse(get_user_model().objects.filter(username="bob").exists())
        self.assertEqual(waiting_for_moderators().get().username, "bob")

    def test_two_sign_ups_cannot_share_an_invitation_s_last_use(self):
        invite = an_invite(max_uses=1)
        ask_to_join(username="bob", email="b@example.org", raw_password="pw", invite=invite)

        with self.assertRaises(InviteSpent):
            ask_to_join(username="carol", email="c@example.org", raw_password="pw", invite=invite)
        invite.refresh_from_db()
        self.assertEqual(invite.uses, 1)

    @override_settings(REGISTRATION_MODE="closed")
    def test_a_sign_up_whose_invitation_ran_out_meanwhile_is_told_so(self):
        invite = an_invite(max_uses=1)

        with patch("users.views_sign_up.usable_invite", return_value=invite):
            Invite.objects.filter(pk=invite.pk).update(uses=1)
            response = asking(self.client, invite=invite.code)

        self.assertEqual(response.status_code, 409)
        self.assertContains(response, "ran out just now", status_code=409)
        self.assertFalse(SignUpRequest.objects.exists())


@override_settings(ACTIVITYPUB_ENABLED=True, ACTIVITYPUB_DOMAIN="https://example.com")
class InvitationLinkTests(TestCase):
    """A member's sign-up link (``?via=``): it names them, and opens nothing."""

    @classmethod
    def setUpTestData(cls):
        cls.camille = get_user_model().objects.create_user("camille", password="pwd")
        cls.film = Movie.objects.create(title="Seen by Camille", tmdb_poster_path="/camille.jpg")
        Watched.objects.create(user=cls.camille, movie=cls.film, watched_date=timezone.now())
        cls.via = via_token(cls.camille)

    def brought_by(self, username="bob"):
        return get_user_model().objects.get(username=username).userprofile.invited_by

    @override_settings(REGISTRATION_MODE="open")
    def test_the_page_names_the_member_with_their_films_and_carries_them_through_the_form(self):
        page = self.client.get(reverse("register"), {"via": self.via})

        self.assertContains(page, "invites you to MovieBuff")
        self.assertContains(page, self.film.poster_url_small)
        self.assertContains(page, f'<input type="hidden" name="via" value="{self.via}">', html=True)
        self.assertContains(page, 'name="password1"')

    @override_settings(REGISTRATION_MODE="open")
    def test_a_form_sent_back_still_names_them(self):
        response = asking(self.client, email="not an address", via=self.via)

        self.assertContains(response, "invites you to MovieBuff")
        self.assertContains(response, self.film.poster_url_small)

    @override_settings(REGISTRATION_MODE="open")
    def test_a_link_nobody_signed_or_for_nobody_to_show_is_ignored(self):
        User = get_user_model()
        gone = User.objects.create_user("gone", password="pwd", is_active=False)
        held = []
        for restriction in Restriction.values:
            member = User.objects.create_user(f"held-{restriction}", password="pwd")
            restrict(member, restriction=restriction)
            held.append(member)
        links = {
            "a name written by hand": "camille",
            "a signature changed": self.via[:-1] + ("A" if self.via[-1] != "A" else "B"),
            "a byte no name holds": "\x00",
            "a member gone": via_token(gone),
            **{f"a member {m.username}": via_token(m) for m in held},
        }
        for name, via in links.items():
            with self.subTest(name):
                page = self.client.get(reverse("register"), {"via": via})

                self.assertNotContains(page, "invites you to MovieBuff")
                self.assertNotContains(page, 'name="via"')
                self.assertContains(page, 'name="password1"')

    @override_settings(REGISTRATION_MODE="open")
    def test_an_open_server_makes_the_account_at_once_brought_by_them(self):
        asking(self.client, via=self.via)

        self.assertEqual(self.brought_by(), self.camille)

    @override_settings(REGISTRATION_MODE="approval")
    def test_it_lets_nobody_past_the_moderators_and_outlasts_their_answer(self):
        asking(self.client, via=self.via)

        self.assertFalse(get_user_model().objects.filter(username="bob").exists())
        asked = waiting_for_moderators().get()
        self.assertEqual(asked.invited_via, self.camille)
        accept(asked)
        self.assertEqual(self.brought_by(), self.camille)

    @MAILS
    @override_settings(REGISTRATION_MODE="open")
    def test_it_lets_nobody_past_the_address_and_outlasts_its_confirmation(self):
        with self.captureOnCommitCallbacks(execute=True):
            asking(self.client, via=self.via)
        self.assertFalse(get_user_model().objects.filter(username="bob").exists())

        self.client.post(the_link())

        self.assertEqual(self.brought_by(), self.camille)

    @override_settings(REGISTRATION_MODE="closed")
    def test_it_opens_no_closed_server(self):
        page = self.client.get(reverse("register"), {"via": self.via})
        asking(self.client, via=self.via)

        self.assertNotContains(page, 'name="password1"')
        self.assertNotContains(page, "invites you to MovieBuff")
        self.assertFalse(SignUpRequest.objects.exists())

    @override_settings(REGISTRATION_MODE="closed")
    def test_an_invitation_code_names_its_own_maker_alone(self):
        invite = an_invite()

        page = self.client.get(reverse("register"), {"invite": invite.code, "via": self.via})
        asking(self.client, invite=invite.code, via=self.via)

        self.assertNotContains(page, "invites you to MovieBuff")
        self.assertEqual(self.brought_by().username, "inviter")

    @override_settings(REGISTRATION_MODE="approval")
    def test_an_inviter_who_leaves_meanwhile_leaves_nothing_behind(self):
        asking(self.client, via=self.via)
        self.camille.delete()

        accept(waiting_for_moderators().get())

        self.assertIsNone(self.brought_by())


@override_settings(ACTIVITYPUB_ENABLED=True, ACTIVITYPUB_DOMAIN="https://example.com")
class BlockedProviderTests(TestCase):
    def test_a_blocked_provider_and_the_domains_under_it_are_refused(self):
        EmailDomainBlock.objects.create(domain="spam.example")

        for address in ("a@spam.example", "a@mx.Spam.Example.", "a@SPAM.EXAMPLE"):
            with self.subTest(address=address):
                response = asking(self.client, email=address)
                self.assertIn("email", response.context["form"].errors)
        self.assertEqual(asking(self.client, email="a@notspam.example").status_code, 302)

    def test_a_provider_named_in_another_script_is_one_block(self):
        EmailDomainBlock.objects.create(domain="xn--bcher-kva.example")

        self.assertEqual(blocked_email_domain("a@BÜCHER.example"), "xn--bcher-kva.example")

    def test_the_nearest_block_is_named(self):
        EmailDomainBlock.objects.create(domain="example")
        EmailDomainBlock.objects.create(domain="mail.example")

        self.assertEqual(blocked_email_domain("a@eu.mail.example"), "mail.example")


@override_settings(ACTIVITYPUB_ENABLED=True, ACTIVITYPUB_DOMAIN="https://example.com")
class ModeTests(TestCase):
    @override_settings(REGISTRATION_MODE="open")
    def test_the_moderators_mode_outranks_the_environment_s(self):
        SignUpSettings.objects.create(pk=1, mode="closed", closed_message="Back in June.")

        page = self.client.get(reverse("register"))
        nodeinfo = self.client.get(reverse("nodeinfo_2_1")).json()

        self.assertEqual(registration_mode(), "closed")
        self.assertContains(page, "Back in June.")
        self.assertNotContains(page, 'name="password1"')
        self.assertIs(nodeinfo["openRegistrations"], False)

    @override_settings(REGISTRATION_MODE="closed")
    def test_no_mode_saved_follows_the_environment(self):
        SignUpSettings.objects.create(pk=1, mode="")

        self.assertEqual(registration_mode(), "closed")

    @override_settings(REGISTRATION_MODE="approval")
    def test_the_moderators_may_require_a_reason_to_join(self):
        SignUpSettings.objects.create(pk=1, reason_required=True)

        bare = asking(self.client)
        given = asking(self.client, "carol", note="I watch a film a day.")

        self.assertIn("note", bare.context["form"].errors)
        self.assertEqual(given.status_code, 302)

    @override_settings(REGISTRATION_MODE="approval")
    def test_no_reason_is_asked_unless_the_moderators_want_one(self):
        SignUpSettings.objects.create(pk=1, reason_required=False)

        self.assertNotContains(self.client.get(reverse("register")), 'name="note"')
        self.assertEqual(asking(self.client, note="Ignored.").status_code, 302)
        self.assertEqual(SignUpRequest.objects.get().note, "")

    @override_settings(REGISTRATION_MODE="open")
    def test_a_reason_is_never_asked_where_nobody_reads_it(self):
        SignUpSettings.objects.create(pk=1, reason_required=True)

        self.assertEqual(asking(self.client).status_code, 302)


@override_settings(ACTIVITYPUB_ENABLED=True, ACTIVITYPUB_DOMAIN="https://example.com")
class AbuseTests(TestCase):
    @MAILS
    def test_one_mailbox_is_sent_only_so_many_links_however_it_is_spelled(self):
        spellings = [
            "victim@example.org",
            '"victim"@example.org',
            "Victim@ex\u00adample.org",
            "victim@\uff45xample.org",
        ]
        with self.captureOnCommitCallbacks(execute=True):
            answers = [
                asking(self.client_class(REMOTE_ADDR=f"203.0.113.{n}"), f"name{n}", email=address)
                for n, address in enumerate(spellings)
            ]

        self.assertEqual(len(mail.outbox), LINKS_TO_AN_ADDRESS_PER_HOUR)
        # Asked all the same: a stranger spending the budget delays the owner, never bars them.
        self.assertEqual(answers[-1].status_code, 302)
        self.assertEqual(SignUpRequest.objects.count(), len(spellings))

    @MAILS
    def test_a_sign_up_that_is_refused_spends_no_link(self):
        get_user_model().objects.create_user("taken", password="pwd")

        with self.captureOnCommitCallbacks(execute=True):
            for n in range(LINKS_TO_AN_ADDRESS_PER_HOUR):
                # Taken between the form's check and the request, as in a race.
                with (
                    patch("users.forms.RegisterForm.clean_username", return_value="taken"),
                    patch("users.forms.RegisterForm.validate_unique"),
                ):
                    refused = asking(self.client_class(REMOTE_ADDR=f"203.0.113.{n}"), "taken")
                self.assertIn("username", refused.context["form"].errors)
            asking(self.client, "bob")

        self.assertEqual(len(mail.outbox), 1)

    @MAILS
    def test_the_link_says_nothing_the_stranger_typed(self):
        with self.captureOnCommitCallbacks(execute=True):
            asking(self.client, "claim_your_refund")

        self.assertNotIn("claim_your_refund", mail.outbox[0].body)
        self.assertNotIn("claim_your_refund", mail.outbox[0].subject)

    @MAILS
    def test_signing_up_opens_no_two_week_session(self):
        response = asking(self.client)

        self.assertNotIn("sessionid", response.cookies)
        self.assertEqual(response.cookies[PENDING]["max-age"], int(CONFIRM_WITHIN.total_seconds()))

    def test_a_trailing_dot_of_another_script_does_not_slip_past_a_block(self):
        EmailDomainBlock.objects.create(domain="spam.example")

        for address in ("a@spam.example\uff0e", "a@spam.example\u3002", "a@spam.example\uff61"):
            with self.subTest(address=address):
                self.assertEqual(blocked_email_domain(address), "spam.example")

    def test_two_spellings_of_one_name_never_make_two_requests(self):
        ask_to_join(username="bob", email="b@example.org", raw_password=A_PASSPHRASE)

        with self.assertRaises(ValidationError):
            ask_to_join(username="BOB", email="c@example.org", raw_password=A_PASSPHRASE)
        self.assertEqual(SignUpRequest.objects.count(), 1)

    @MAILS
    def test_a_name_is_free_again_as_soon_as_its_link_runs_out(self):
        with self.captureOnCommitCallbacks(execute=True):
            ask_to_join(username="bob", email="b@example.org", raw_password=A_PASSPHRASE)
        SignUpRequest.objects.update(
            confirm_sent_at=timezone.now() - CONFIRM_WITHIN - timedelta(minutes=1)
        )

        response = asking(self.client, "bob", email="other@example.org")

        self.assertEqual(response.status_code, 302)
        self.assertEqual(SignUpRequest.objects.get().email, "other@example.org")


@MAILS
@override_settings(ACTIVITYPUB_ENABLED=True, ACTIVITYPUB_DOMAIN="https://example.com")
class GateAtConfirmationTests(TestCase):
    def confirm_one(self, **asked):
        with self.captureOnCommitCallbacks(execute=True):
            ask_to_join(username="bob", email="b@example.org", raw_password=A_PASSPHRASE, **asked)
        return the_link()

    def assert_left_for_the_moderators(self, link):
        self.client.post(link)
        self.assertFalse(get_user_model().objects.filter(username="bob").exists())
        self.assertEqual(waiting_for_moderators().get().username, "bob")

    def test_a_withdrawn_invitation_makes_no_account_after_all(self):
        invite = an_invite()
        link = self.confirm_one(needs_approval=False, invite=invite)
        Invite.objects.filter(pk=invite.pk).update(revoked_at=timezone.now())

        self.assert_left_for_the_moderators(link)

    @override_settings(REGISTRATION_MODE="open")
    def test_sign_ups_closed_since_make_no_account(self):
        link = self.confirm_one(needs_approval=False)
        SignUpSettings.objects.create(pk=1, mode="closed")

        self.assert_left_for_the_moderators(link)

    @override_settings(REGISTRATION_MODE="open")
    def test_a_provider_blocked_since_makes_no_account(self):
        link = self.confirm_one(needs_approval=False)
        EmailDomainBlock.objects.create(domain="example.org")

        self.assert_left_for_the_moderators(link)

    @override_settings(REGISTRATION_MODE="open")
    def test_nothing_closed_since_makes_the_account(self):
        link = self.confirm_one(needs_approval=False)

        self.client.post(link)

        self.assertTrue(get_user_model().objects.filter(username="bob").exists())

    def test_a_request_in_any_state_can_be_deleted_writing_to_nobody(self):
        self.confirm_one()

        self.assertTrue(drop(SignUpRequest.objects.get()))
        self.assertFalse(SignUpRequest.objects.exists())
        self.assertEqual(len(mail.outbox), 1)


@override_settings(ACTIVITYPUB_ENABLED=True, ACTIVITYPUB_DOMAIN="https://example.com")
class InviterGoneTests(TestCase):
    def test_an_inviter_s_invitations_go_with_their_account(self):
        invite = an_invite()

        invite.created_by.delete()

        self.assertFalse(Invite.objects.filter(pk=invite.pk).exists())

    @override_settings(REGISTRATION_MODE="closed")
    def test_a_deactivated_inviter_s_invitation_opens_nothing(self):
        invite = an_invite()
        get_user_model().objects.filter(pk=invite.created_by_id).update(is_active=False)

        page = self.client.get(reverse("register"), {"invite": invite.code})
        with self.assertRaises(InviteSpent):
            ask_to_join(username="bob", email="b@example.org", raw_password="pw", invite=invite)

        self.assertContains(page, "can no longer be used")

    @MAILS
    def test_an_inviter_deactivated_before_the_address_is_confirmed_leaves_it_to_moderators(self):
        invite = an_invite()
        with self.captureOnCommitCallbacks(execute=True):
            ask_to_join(username="bob", email="b@example.org", raw_password="pw", invite=invite)
        get_user_model().objects.filter(pk=invite.created_by_id).update(is_active=False)

        self.client.post(the_link())

        self.assertFalse(get_user_model().objects.filter(username="bob").exists())
        self.assertEqual(waiting_for_moderators().get().username, "bob")
