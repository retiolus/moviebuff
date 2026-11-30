"""Signing up: one name however it is typed, and an account made the way the server says."""

from datetime import timedelta
from unittest.mock import patch

from celery.schedules import crontab
from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.hashers import make_password
from django.db import IntegrityError
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone, translation

from fedi.models import FediActor
from moderation.models import ServerRule
from users.forms import RegisterForm
from users.models import SIGN_UP_KEPT_FOR, SignUpRequest, SignUpSettings
from users.selectors_sign_ups import sign_up_standing
from users.services import NameTaken, accept, ask_to_join, expire_sign_ups
from users.tasks import expire_unanswered_sign_ups
from users.views_sign_up import SIGN_UPS_PER_HOUR


def sign_up(username):
    return RegisterForm(
        data={
            "username": username,
            "email": "x@example.org",
            "password1": "a long enough passphrase",
            "password2": "a long enough passphrase",
            "agree": "on",
        }
    )


class SigningUpTests(TestCase):
    # A domain without a dot is the one the new names' rule lets through.
    @override_settings(ACTIVITYPUB_DOMAIN="https://moviebuffhost")
    def test_nobody_takes_the_server_s_own_name_however_it_is_spelled(self):
        for name in ("MovieBuffHost", "\uff4dovieBuffHost"):
            with self.subTest(name=name):
                form = sign_up(name)

                self.assertFalse(form.is_valid())
                self.assertIn("username", form.errors)

    def test_a_name_kept_for_the_server_and_its_staff_is_refused(self):
        for name in ("admin", "Moderator", "SUPPORT", "abuse"):
            with self.subTest(name=name):
                form = sign_up(name)

                self.assertFalse(form.is_valid())
                self.assertEqual(form.errors.as_data()["username"][0].code, "reserved")

    def test_a_new_name_is_up_to_thirty_letters_digits_and_underscores(self):
        for name, valid in (
            ("Dora_1984", True),
            ("d" * 30, True),
            ("d" * 31, False),
            ("dora@elsewhere.example", False),
            ("dora.explorer", False),
            ("dora-explorer", False),
            ("dora explorer", False),
            ("élodie", False),
        ):
            with self.subTest(name=name):
                self.assertIs(sign_up(name).is_valid(), valid)

    def test_a_name_taken_before_the_rule_still_signs_in(self):
        get_user_model().objects.create_user(username="dora.explorer", password=A_PASSPHRASE)

        self.assertTrue(self.client.login(username="dora.explorer", password=A_PASSPHRASE))

    def test_nobody_signs_up_without_agreeing_to_the_rules_and_terms(self):
        form = RegisterForm(
            data={
                "username": "dora",
                "email": "x@example.org",
                "password1": "a long enough passphrase",
                "password2": "a long enough passphrase",
            }
        )

        self.assertFalse(form.is_valid())
        self.assertIn("agree", form.errors)

    def test_a_taken_name_typed_in_other_characters_is_still_taken(self):
        get_user_model().objects.create_user(username="alice", password="pwd")

        form = sign_up("Ａlice")

        self.assertFalse(form.is_valid())
        self.assertIn("username", form.errors)


A_PASSPHRASE = "a long enough passphrase"


def asking(client, username="bob", **extra):
    return client.post(
        reverse("register"),
        {
            "username": username,
            "email": "bob@example.org",
            "password1": A_PASSPHRASE,
            "password2": A_PASSPHRASE,
            "agree": "on",
            **extra,
        },
    )


@override_settings(ACTIVITYPUB_ENABLED=True, ACTIVITYPUB_DOMAIN="https://example.com")
class RegistrationModeTests(TestCase):
    @override_settings(REGISTRATION_MODE="open")
    def test_an_open_server_makes_the_account_at_once(self):
        response = asking(self.client)

        self.assertRedirects(response, reverse("login"), fetch_redirect_response=False)
        member = get_user_model().objects.get(username="bob")
        self.assertIsNotNone(member.userprofile.terms_accepted_at)

    @override_settings(REGISTRATION_MODE="approval")
    def test_a_server_that_approves_makes_nothing_but_the_request(self):
        SignUpSettings.objects.create(pk=1, reason_required=True)

        response = asking(self.client, note="I log every film I see.")

        self.assertRedirects(response, reverse("login"), fetch_redirect_response=False)
        self.assertFalse(get_user_model().objects.exists())
        self.assertFalse(FediActor.objects.exists())
        asked = SignUpRequest.objects.get()
        self.assertEqual(asked.note, "I log every film I see.")
        self.assertNotEqual(asked.password, A_PASSPHRASE)

    @override_settings(REGISTRATION_MODE="closed")
    def test_a_closed_server_makes_nothing_and_says_so(self):
        page = self.client.get(reverse("register"))
        asking(self.client)

        self.assertContains(page, "new accounts")
        self.assertNotContains(page, 'name="password1"')
        self.assertFalse(get_user_model().objects.exists())
        self.assertFalse(SignUpRequest.objects.exists())

    def test_a_name_somebody_is_waiting_on_is_taken(self):
        ask_to_join(username="bob", email="b@example.org", raw_password=A_PASSPHRASE)

        form = sign_up("BOB")

        self.assertFalse(form.is_valid())
        self.assertIn("username", form.errors)

    def test_signing_in_while_waiting_says_so_to_the_applicant_alone(self):
        ask_to_join(username="bob", email="b@example.org", raw_password=A_PASSPHRASE)

        right = self.client.post(reverse("login"), {"username": "bob", "password": A_PASSPHRASE})
        wrong = self.client.post(reverse("login"), {"username": "bob", "password": "not it"})

        self.assertContains(right, "waiting for a moderator")
        self.assertNotContains(wrong, "waiting for a moderator")

    def test_each_spelling_asked_for_at_once_is_told_it_is_waiting(self):
        ask_to_join(username="bob", email="b@example.org", raw_password=A_PASSPHRASE)
        # As two spellings asked for at once could leave them, before names were held
        # under a lock: rows of that time are still read.
        SignUpRequest.objects.create(
            username="Bob",
            email="c@example.org",
            password=make_password("another long passphrase"),
        )

        self.assertEqual(sign_up_standing("Bob", "another long passphrase").email, "c@example.org")
        self.assertEqual(sign_up_standing("bob", A_PASSPHRASE).email, "b@example.org")

    @override_settings(REGISTRATION_MODE="approval")
    def test_a_name_asked_for_by_another_request_meanwhile_is_said_to_be_taken(self):
        def raced(**asked):
            ask_to_join(**asked)
            return ask_to_join(**asked)

        with patch("users.views_sign_up.ask_to_join", side_effect=raced):
            response = asking(self.client)

        self.assertEqual(response.status_code, 200)
        self.assertIn("username", response.context["form"].errors)

    def test_accepting_makes_the_account_with_the_password_chosen(self):
        asked = ask_to_join(username="bob", email="b@example.org", raw_password=A_PASSPHRASE)

        member = accept(asked)

        self.assertFalse(SignUpRequest.objects.exists())
        self.assertTrue(member.check_password(A_PASSPHRASE))
        self.assertTrue(FediActor.objects.filter(user=member).exists())
        self.assertTrue(
            self.client.login(username="bob", password=A_PASSPHRASE), "the member cannot sign in"
        )

    @override_settings(REGISTRATION_MODE="approval")
    def test_when_the_applicant_agreed_is_carried_to_the_account(self):
        asking(self.client, note="Hello")
        asked = SignUpRequest.objects.get()
        self.assertIsNotNone(asked.terms_accepted_at)

        member = get_user_model().objects.get(pk=accept(asked).pk)

        self.assertEqual(member.userprofile.terms_accepted_at, asked.terms_accepted_at)

    def test_a_name_taken_since_is_not_made_twice(self):
        asked = ask_to_join(username="bob", email="b@example.org", raw_password=A_PASSPHRASE)
        get_user_model().objects.create_user(username="Bob", password="pwd")

        with self.assertRaises(NameTaken):
            accept(asked)
        self.assertTrue(SignUpRequest.objects.exists())

    def test_a_name_nobody_waits_on_costs_a_sign_in_as_long_as_one_somebody_does(self):
        with patch("users.selectors_sign_ups.make_password") as hashed:
            self.assertIsNone(sign_up_standing("nobody", "a guess"))

        hashed.assert_called_once_with("a guess")

    def test_a_request_answered_meanwhile_makes_nothing(self):
        asked = ask_to_join(username="bob", email="b@example.org", raw_password=A_PASSPHRASE)
        SignUpRequest.objects.filter(pk=asked.pk).delete()

        self.assertIsNone(accept(asked))
        self.assertFalse(get_user_model().objects.exists())

    def test_a_failure_that_is_not_the_name_being_taken_is_not_called_so(self):
        asked = ask_to_join(username="bob", email="b@example.org", raw_password=A_PASSPHRASE)

        with (
            patch.object(get_user_model(), "save", side_effect=IntegrityError),
            self.assertRaises(IntegrityError),
        ):
            accept(asked)

    def test_the_admin_shows_the_requests_and_answers_none(self):
        asked = ask_to_join(username="bob", email="b@example.org", raw_password=A_PASSPHRASE)
        self.client.force_login(get_user_model().objects.create_superuser("root", password="pwd"))
        changelist = reverse("admin:users_signuprequest_changelist")

        page = self.client.get(changelist)
        self.client.post(changelist, {"action": "delete_selected", "_selected_action": [asked.pk]})

        self.assertContains(page, "bob")
        self.assertNotContains(page, "accept_sign_ups")
        self.assertNotContains(page, asked.password)
        self.assertTrue(SignUpRequest.objects.filter(pk=asked.pk).exists())

    def test_the_requests_are_named_in_the_moderator_s_language(self):
        with translation.override("fr"):
            self.assertEqual(str(SignUpRequest._meta.verbose_name_plural), "demandes d’inscription")

    @override_settings(REGISTRATION_MODE="approval")
    def test_one_address_sends_only_so_many_sign_ups_in_an_hour(self):
        for number in range(SIGN_UPS_PER_HOUR):
            self.assertEqual(asking(self.client, f"bob{number}").status_code, 302)

        refused = asking(self.client, "one_too_many")

        self.assertEqual(refused.status_code, 429)
        self.assertContains(refused, "Try again later", status_code=429)
        self.assertEqual(SignUpRequest.objects.count(), SIGN_UPS_PER_HOUR)

    @override_settings(REGISTRATION_MODE="approval")
    def test_the_turn_of_the_hour_hands_no_fresh_allowance(self):
        with patch("moviebuff.throttle.time.time", return_value=7190.0):
            for number in range(SIGN_UPS_PER_HOUR):
                self.assertEqual(asking(self.client, f"bob{number}").status_code, 302)
        with patch("moviebuff.throttle.time.time", return_value=7210.0):
            refused = asking(self.client, "just_past_the_hour")

        self.assertEqual(refused.status_code, 429)

    def test_a_sign_up_nobody_answered_for_a_month_is_dropped_and_its_name_freed(self):
        old = ask_to_join(username="bob", email="b@example.org", raw_password=A_PASSPHRASE)
        ask_to_join(username="carol", email="c@example.org", raw_password=A_PASSPHRASE)
        SignUpRequest.objects.filter(pk=old.pk).update(
            created_at=timezone.now() - SIGN_UP_KEPT_FOR - timedelta(minutes=1)
        )

        self.assertEqual(expire_sign_ups(), 1)

        self.assertEqual(list(SignUpRequest.objects.values_list("username", flat=True)), ["carol"])
        self.assertTrue(sign_up("bob").is_valid())

    def test_the_unanswered_are_dropped_on_a_clock(self):
        scheduled = settings.CELERY_BEAT_SCHEDULE["expire-sign-ups"]

        self.assertEqual(scheduled["task"], expire_unanswered_sign_ups.name)
        self.assertEqual(scheduled["schedule"], crontab(minute=37))


class SignUpPageWordsTests(TestCase):
    def test_every_field_offers_its_own_name_as_a_hint(self):
        page = self.client.get(reverse("register")).content.decode()

        self.assertIn('placeholder="Email"', page)
        self.assertNotIn('placeholder="None"', page)

    def test_each_field_says_what_it_takes_in_one_line(self):
        page = self.client.get(reverse("register"))

        self.assertContains(
            page, '<div class="form-text" id="id_username_helptext">Letters, digits'
        )
        self.assertContains(page, 'aria-describedby="id_username_helptext"')
        self.assertContains(page, "At least 8 characters")
        self.assertNotContains(page, "150 characters")
        self.assertNotContains(page, "too similar")
        self.assertNotContains(page, "Enter the same password")

    def test_the_rules_are_agreed_to_by_one_box_that_links_to_them(self):
        ServerRule.objects.create(text="Be kind")

        page = self.client.get(reverse("register"))

        self.assertContains(page, f'href="{reverse("about")}#rules-title"')
        self.assertContains(page, f'href="{reverse("about_terms")}"')
        self.assertNotContains(page, "Be kind")

    @override_settings(EMAIL_HOST="smtp.example.org")
    def test_the_confirmation_link_is_announced_under_the_address_it_goes_to(self):
        page = self.client.get(reverse("register"))

        self.assertContains(
            page,
            '<div class="form-text" id="id_email_helptext">We will send a confirmation link',
        )

    @override_settings(EMAIL_HOST="")
    def test_no_link_is_announced_by_a_server_that_sends_no_mail(self):
        self.assertNotContains(self.client.get(reverse("register")), "confirmation link")

    def test_the_moderators_approving_each_account_is_said_only_where_they_do(self):
        for mode, said in (("approval", True), ("open", False)):
            with self.subTest(mode=mode), override_settings(REGISTRATION_MODE=mode):
                page = self.client.get(reverse("register")).content.decode()

                self.assertIs("A moderator approves each new account." in page, said)

    def test_the_way_between_signing_in_and_signing_up_is_in_the_reader_s_language(self):
        sign_up_page = self.client.get(reverse("register"), HTTP_ACCEPT_LANGUAGE="fr")
        sign_in_page = self.client.get(reverse("login"), HTTP_ACCEPT_LANGUAGE="fr")

        self.assertContains(sign_up_page, "Déjà un compte ?")
        self.assertContains(sign_in_page, "Pas encore de compte ?")
