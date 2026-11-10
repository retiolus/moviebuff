"""Two-step sign-in: turning it on and off, and signing in with it."""

import time
from datetime import timedelta
from unittest.mock import patch
from urllib.parse import quote

from django.conf import settings
from django.contrib import admin
from django.contrib.auth import SESSION_KEY, get_user_model
from django.test import Client, SimpleTestCase, TestCase
from django.urls import reverse
from django.utils import timezone
from django_otp.oath import TOTP
from django_otp.plugins.otp_static.models import StaticDevice
from django_otp.plugins.otp_totp.models import TOTPDevice

from users.models import WrongAppCode
from users.tasks import end_other_sessions_again, forget_wrong_codes
from users.two_factor import (
    APP_WRONG_PER_DAY,
    BACKUP_CODE_COUNT,
    PENDING_KEY,
    backup_codes_left,
    confirm_enrolment,
    has_two_factor,
    pending_device,
)


def code_for(device: TOTPDevice, steps_ahead: int = 0) -> str:
    """The code the member's app shows, ``steps_ahead`` periods from now."""
    totp = TOTP(device.bin_key, device.step, device.t0, device.digits, device.drift)
    totp.time = time.time() + steps_ahead * device.step
    return str(totp.token()).zfill(device.digits)


def two_factor_on(user) -> tuple[TOTPDevice, list[str]]:
    """Turn it on for ``user``; the device keeps the code that did it as ``enrol_code``."""
    device = pending_device({}, user)
    code = code_for(device)
    codes = confirm_enrolment(user, device, code)
    device.refresh_from_db()
    device.enrol_code = code
    return device, codes


class SigningInTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.member = get_user_model().objects.create_user("alice", password="pass-for-tests")
        cls.device, cls.backup_codes = two_factor_on(cls.member)

    def sign_in(self, next_url=""):
        address = reverse("login") + (f"?next={next_url}" if next_url else "")
        return self.client.post(address, {"username": "alice", "password": "pass-for-tests"})

    def signed_in(self) -> bool:
        return SESSION_KEY in self.client.session

    def test_without_it_the_password_alone_signs_in(self):
        get_user_model().objects.create_user("bob", password="pass-for-tests")

        answer = self.client.post(
            reverse("login"), {"username": "bob", "password": "pass-for-tests"}
        )

        self.assertEqual(answer.status_code, 302)
        self.assertTrue(self.signed_in())

    def test_the_password_alone_only_earns_the_page_asking_for_a_code(self):
        answer = self.sign_in()

        self.assertRedirects(answer, reverse("login_verify"), fetch_redirect_response=False)
        self.assertFalse(self.signed_in())

    def test_a_right_code_signs_in_and_goes_where_it_was_asked(self):
        self.sign_in(next_url="/settings/")

        answer = self.client.post(reverse("login_verify"), {"code": code_for(self.device, 1)})

        self.assertRedirects(answer, "/settings/", fetch_redirect_response=False)
        self.assertTrue(self.signed_in())
        self.assertNotIn("two_factor_pending", self.client.session)

    def test_a_next_address_off_this_site_is_not_followed(self):
        self.sign_in(next_url="https://elsewhere.example/")

        answer = self.client.post(reverse("login_verify"), {"code": code_for(self.device, 1)})

        self.assertNotIn("elsewhere.example", answer["Location"])

    def test_a_wrong_code_signs_nobody_in(self):
        self.sign_in()

        answer = self.client.post(reverse("login_verify"), {"code": "000000"})

        self.assertEqual(answer.status_code, 400)
        self.assertContains(answer, "That code is not right", status_code=400)
        self.assertFalse(self.signed_in())

    def test_a_code_already_used_is_refused(self):
        self.sign_in()
        answer = self.client.post(reverse("login_verify"), {"code": self.device.enrol_code})

        self.assertEqual(answer.status_code, 400)
        self.assertFalse(self.signed_in())

    def test_a_backup_code_signs_in_once(self):
        code = self.backup_codes[0]

        self.sign_in()
        first = self.client.post(reverse("login_verify"), {"code": code.upper()}, follow=True)
        self.assertTrue(self.signed_in())
        self.assertContains(first, "9 are left")

        self.client.logout()
        self.sign_in()
        second = self.client.post(reverse("login_verify"), {"code": code})
        self.assertEqual(second.status_code, 400)
        self.assertFalse(self.signed_in())

    def test_the_code_must_come_within_minutes_of_the_password(self):
        self.sign_in()
        later = time.time() + 301

        with patch("users.views_two_factor.time.time", return_value=later):
            answer = self.client.post(reverse("login_verify"), {"code": code_for(self.device, 1)})

        self.assertRedirects(answer, reverse("login"), fetch_redirect_response=False)
        self.assertFalse(self.signed_in())

    def test_a_deactivated_account_is_not_signed_in_by_a_code(self):
        self.sign_in()
        get_user_model().objects.filter(pk=self.member.pk).update(is_active=False)

        answer = self.client.post(reverse("login_verify"), {"code": code_for(self.device, 1)})

        self.assertRedirects(answer, reverse("login"), fetch_redirect_response=False)
        self.assertFalse(self.signed_in())
        self.assertNotContains(self.client.get(reverse("login")), "not given in time")

    def test_signing_in_as_somebody_else_still_asks_for_their_code(self):
        bob = get_user_model().objects.create_user("bob", password="pass-for-tests")
        self.client.force_login(bob)

        self.sign_in()
        page = self.client.get(reverse("login_verify"))
        answer = self.client.post(reverse("login_verify"), {"code": code_for(self.device, 1)})

        self.assertEqual(page.status_code, 200)
        self.assertEqual(answer.status_code, 302)
        self.assertEqual(self.client.session[SESSION_KEY], str(self.member.pk))

    def test_a_backup_code_of_digits_only_still_works(self):
        backup = StaticDevice.objects.get(user=self.member)
        backup.token_set.create(token="23456723")
        self.sign_in()

        answer = self.client.post(reverse("login_verify"), {"code": "23456723"})

        self.assertEqual(answer.status_code, 302)
        self.assertTrue(self.signed_in())

    def test_a_long_wait_after_wrong_codes_is_said_in_minutes(self):
        TOTPDevice.objects.filter(pk=self.device.pk).update(
            throttling_failure_count=8, throttling_failure_timestamp=timezone.now()
        )
        self.sign_in()

        answer = self.client.post(reverse("login_verify"), {"code": code_for(self.device, 1)})

        self.assertContains(answer, "Wait 3 minutes", status_code=400)

    def test_wrong_codes_never_lock_the_app_for_more_than_minutes(self):
        TOTPDevice.objects.filter(pk=self.device.pk).update(
            throttling_failure_count=40, throttling_failure_timestamp=timezone.now()
        )
        self.sign_in()

        answer = self.client.post(reverse("login_verify"), {"code": code_for(self.device, 1)})

        self.assertContains(answer, "Wait 9 minutes", status_code=400)

    def test_the_code_page_without_a_password_first_sends_back_to_sign_in(self):
        answer = self.client.get(reverse("login_verify"), follow=True)

        self.assertRedirects(answer, reverse("login"))
        self.assertNotContains(answer, "not given in time")

    def test_the_code_page_sends_somebody_signed_in_to_their_feed(self):
        self.client.force_login(self.member)

        answer = self.client.get(reverse("login_verify"))

        self.assertRedirects(answer, "/subscribed", fetch_redirect_response=False)

    def test_an_apps_typo_does_not_count_against_the_backup_codes(self):
        self.sign_in()
        self.client.post(reverse("login_verify"), {"code": "000000"})

        backup = StaticDevice.objects.get(user=self.member)
        self.assertEqual(backup.throttling_failure_count, 0)
        answer = self.client.post(reverse("login_verify"), {"code": self.backup_codes[0]})
        self.assertEqual(answer.status_code, 302)
        self.assertTrue(self.signed_in())

    def test_the_last_backup_code_says_to_make_new_ones_now(self):
        StaticDevice.objects.get(user=self.member).token_set.exclude(
            token=self.backup_codes[0]
        ).delete()
        self.sign_in()

        answer = self.client.post(
            reverse("login_verify"), {"code": self.backup_codes[0]}, follow=True
        )

        self.assertContains(answer, "0 are left. Make new ones now")

    def test_a_right_code_typed_straight_after_a_wrong_one_is_told_to_wait(self):
        self.sign_in()
        self.client.post(reverse("login_verify"), {"code": "000000"})

        answer = self.client.post(reverse("login_verify"), {"code": code_for(self.device, 1)})

        self.assertContains(answer, "Too soon after a wrong code", status_code=400)
        self.assertFalse(self.signed_in())

    def test_a_typo_of_odd_length_counts_against_no_device(self):
        self.sign_in()
        for typo in ("1234567", "12345678", "98765"):
            self.client.post(reverse("login_verify"), {"code": typo})

        self.assertEqual(StaticDevice.objects.get(user=self.member).throttling_failure_count, 0)
        answer = self.client.post(reverse("login_verify"), {"code": self.backup_codes[0]})
        self.assertEqual(answer.status_code, 302)

    def test_after_a_day_of_wrong_app_codes_only_a_backup_code_signs_in(self):
        WrongAppCode.objects.bulk_create(
            WrongAppCode(user=self.member) for _ in range(APP_WRONG_PER_DAY)
        )
        self.sign_in()

        refused = self.client.post(reverse("login_verify"), {"code": code_for(self.device, 1)})
        self.assertContains(refused, "Use one of your backup codes", status_code=400)
        self.assertFalse(self.signed_in())

        answer = self.client.post(reverse("login_verify"), {"code": self.backup_codes[0]})
        self.assertEqual(answer.status_code, 302)

    def test_wrong_app_codes_count_for_a_day_whatever_the_owner_does(self):
        """A right code clearing the count would hand an attacker a fresh allowance."""
        WrongAppCode.objects.create(user=self.member, at=timezone.now() - timedelta(days=2))
        self.sign_in()
        self.client.post(reverse("login_verify"), {"code": "000000"})
        TOTPDevice.objects.filter(pk=self.device.pk).update(throttling_failure_timestamp=None)

        self.client.post(reverse("login_verify"), {"code": code_for(self.device, 1)})

        self.assertTrue(self.signed_in())
        self.assertEqual(WrongAppCode.objects.filter(user=self.member).count(), 1)

    def test_digits_from_another_script_are_just_a_wrong_code(self):
        self.sign_in()

        answer = self.client.post(reverse("login_verify"), {"code": "²²²²²²"})

        self.assertEqual(answer.status_code, 400)

    def test_a_password_change_voids_a_sign_in_under_way(self):
        self.sign_in()
        owner = Client()
        owner.force_login(self.member)
        owner.post(
            reverse("password_change"),
            {
                "old_password": "pass-for-tests",
                "new_password1": "a-new-pass-for-tests",
                "new_password2": "a-new-pass-for-tests",
                "code": self.backup_codes[0],
            },
        )

        answer = self.client.post(reverse("login_verify"), {"code": code_for(self.device, 1)})

        self.assertRedirects(answer, reverse("login"), fetch_redirect_response=False)
        self.assertFalse(self.signed_in())

    def test_the_admins_password_change_leads_to_this_ones(self):
        answer = self.client.get("/admin/password_change/")

        self.assertRedirects(answer, reverse("password_change"), fetch_redirect_response=False)

    def test_codes_are_not_guessed_without_end(self):
        self.sign_in()
        for _ in range(10):
            self.client.post(reverse("login_verify"), {"code": "000000"})

        answer = self.client.post(reverse("login_verify"), {"code": code_for(self.device, 1)})

        self.assertEqual(answer.status_code, 429)
        self.assertFalse(self.signed_in())

    def test_the_admins_own_sign_in_leads_to_this_one(self):
        answer = self.client.get("/admin/login/?next=/admin/")

        self.assertRedirects(
            answer, reverse("login") + "?next=/admin/", fetch_redirect_response=False
        )


class TurningItOnTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.member = get_user_model().objects.create_user("alice", password="pass-for-tests")

    def setUp(self):
        self.client.force_login(self.member)

    def pending(self, client=None) -> TOTPDevice:
        """The device the page just showed to ``client``, as its app holds it."""
        key = (client or self.client).session[PENDING_KEY]
        return TOTPDevice(user=self.member, key=key)

    def test_the_page_shows_the_qr_code_the_link_and_the_key(self):
        answer = self.client.get(reverse("two_factor_enrol"))

        self.assertContains(answer, "<svg")
        self.assertContains(answer, "viewBox")
        self.assertContains(answer, f"shows under {settings.OTP_TOTP_ISSUER}.")
        self.assertContains(answer, "otpauth://totp/")
        self.assertIn("no-store", answer["Cache-Control"])
        self.assertFalse(has_two_factor(self.member))

    def test_a_secret_shown_to_another_session_never_becomes_the_second_step(self):
        glimpse = Client()
        glimpse.force_login(self.member)
        glimpse.get(reverse("two_factor_enrol"))
        seen = self.pending(glimpse)
        self.client.get(reverse("two_factor_enrol"))

        self.client.post(
            reverse("two_factor_enrol"),
            {"password": "pass-for-tests", "code": code_for(self.pending())},
        )

        self.assertTrue(has_two_factor(self.member))
        stranger = Client()
        stranger.post(reverse("login"), {"username": "alice", "password": "pass-for-tests"})
        answer = stranger.post(reverse("login_verify"), {"code": code_for(seen, 1)})
        self.assertEqual(answer.status_code, 400)
        self.assertNotIn(SESSION_KEY, stranger.session)

    def test_the_secret_stays_the_same_until_it_is_confirmed(self):
        first = self.client.get(reverse("two_factor_enrol")).context["secret"]
        again = self.client.get(reverse("two_factor_enrol")).context["secret"]

        self.assertEqual(first, again)

    def test_digits_from_another_script_are_refused_without_breaking(self):
        self.client.get(reverse("two_factor_enrol"))

        answer = self.client.post(
            reverse("two_factor_enrol"), {"password": "pass-for-tests", "code": "²²²²²²"}
        )

        self.assertEqual(answer.status_code, 400)

    def test_turning_it_on_again_starts_from_a_clean_count(self):
        WrongAppCode.objects.bulk_create(
            WrongAppCode(user=self.member) for _ in range(APP_WRONG_PER_DAY)
        )
        self.client.get(reverse("two_factor_enrol"))

        self.client.post(
            reverse("two_factor_enrol"),
            {"password": "pass-for-tests", "code": code_for(self.pending())},
        )

        self.assertFalse(WrongAppCode.objects.filter(user=self.member).exists())

    def test_a_wrong_first_code_turns_nothing_on(self):
        self.client.get(reverse("two_factor_enrol"))

        answer = self.client.post(
            reverse("two_factor_enrol"), {"password": "pass-for-tests", "code": "000000"}
        )

        self.assertEqual(answer.status_code, 400)
        self.assertFalse(has_two_factor(self.member))

    def test_the_first_right_code_turns_it_on_and_shows_the_backup_codes_once(self):
        self.client.get(reverse("two_factor_enrol"))
        device = self.pending()

        answer = self.client.post(
            reverse("two_factor_enrol"), {"password": "pass-for-tests", "code": code_for(device)}
        )

        self.assertTrue(has_two_factor(self.member))
        self.assertEqual(len(answer.context["codes"]), BACKUP_CODE_COUNT)
        self.assertIn("no-store", answer["Cache-Control"])
        self.assertEqual(backup_codes_left(self.member), BACKUP_CODE_COUNT)

    def test_without_the_password_a_borrowed_session_turns_nothing_on(self):
        self.client.get(reverse("two_factor_enrol"))
        device = self.pending()

        answer = self.client.post(
            reverse("two_factor_enrol"), {"password": "wrong", "code": code_for(device)}
        )

        self.assertEqual(answer.status_code, 400)
        self.assertFalse(has_two_factor(self.member))

    def test_turning_it_on_signs_out_every_other_session(self):
        elsewhere = Client()
        elsewhere.force_login(self.member)
        self.client.get(reverse("two_factor_enrol"))
        device = self.pending()

        self.client.post(
            reverse("two_factor_enrol"), {"password": "pass-for-tests", "code": code_for(device)}
        )

        self.assertNotIn(SESSION_KEY, elsewhere.session)
        self.assertEqual(elsewhere.get(reverse("settings")).status_code, 302)
        self.assertEqual(self.client.get(reverse("settings")).status_code, 200)

    def test_the_settings_panel_says_where_it_stands(self):
        off = self.client.get(reverse("settings") + "?tab=security")
        self.assertContains(off, reverse("two_factor_enrol"))

        two_factor_on(self.member)
        on = self.client.get(reverse("settings") + "?tab=security")
        self.assertContains(on, "10 backup codes left.")
        self.assertContains(on, reverse("two_factor_off"))


class ChangingItTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.member = get_user_model().objects.create_user("alice", password="pass-for-tests")
        cls.device, cls.backup_codes = two_factor_on(cls.member)

    def setUp(self):
        self.client.force_login(self.member)

    def test_new_backup_codes_need_the_password_and_a_code_and_end_the_old_ones(self):
        refused = self.client.post(
            reverse("two_factor_codes"), {"password": "wrong", "code": self.backup_codes[1]}
        )
        self.assertEqual(refused.status_code, 400)
        password_only = self.client.post(
            reverse("two_factor_codes"), {"password": "pass-for-tests", "code": ""}
        )
        self.assertEqual(password_only.status_code, 400)
        self.assertNotIn("codes", password_only.context)
        wrong_code = self.client.post(
            reverse("two_factor_codes"), {"password": "pass-for-tests", "code": "000000"}
        )
        self.assertEqual(wrong_code.status_code, 400)
        self.assertNotIn("codes", wrong_code.context)
        a_while_ago = timezone.now() - timedelta(hours=1)
        TOTPDevice.objects.filter(user=self.member).update(throttling_failure_timestamp=a_while_ago)

        answer = self.client.post(
            reverse("two_factor_codes"),
            {"password": "pass-for-tests", "code": code_for(self.device, 1)},
        )

        fresh = answer.context["codes"]
        self.assertEqual(len(fresh), BACKUP_CODE_COUNT)
        self.assertTrue(set(fresh).isdisjoint(self.backup_codes))
        self.assertEqual(backup_codes_left(self.member), BACKUP_CODE_COUNT)

    def test_turning_it_off_needs_the_password_and_a_code(self):
        no_code = self.client.post(
            reverse("two_factor_off"), {"password": "pass-for-tests", "code": "000000"}
        )
        self.assertEqual(no_code.status_code, 400)
        no_password = self.client.post(
            reverse("two_factor_off"), {"password": "wrong", "code": code_for(self.device, 1)}
        )
        self.assertEqual(no_password.status_code, 400)
        self.assertTrue(has_two_factor(self.member))
        a_while_ago = timezone.now() - timedelta(hours=1)
        for model in (TOTPDevice, StaticDevice):
            model.objects.filter(user=self.member).update(throttling_failure_timestamp=a_while_ago)

        self.client.post(
            reverse("two_factor_off"),
            {"password": "pass-for-tests", "code": self.backup_codes[0]},
        )

        self.assertFalse(has_two_factor(self.member))
        self.assertFalse(StaticDevice.objects.filter(user=self.member).exists())

    def test_the_password_changes_only_with_a_code_too(self):
        refused = self.client.post(
            reverse("password_change"),
            {
                "old_password": "pass-for-tests",
                "new_password1": "a-new-pass-for-tests",
                "new_password2": "a-new-pass-for-tests",
                "code": "000000",
            },
        )
        self.member.refresh_from_db()
        self.assertEqual(refused.status_code, 200)
        self.assertTrue(self.member.check_password("pass-for-tests"))

        self.client.post(
            reverse("password_change"),
            {
                "old_password": "pass-for-tests",
                "new_password1": "a-new-pass-for-tests",
                "new_password2": "a-new-pass-for-tests",
                "code": self.backup_codes[0],
            },
        )
        self.member.refresh_from_db()
        self.assertTrue(self.member.check_password("a-new-pass-for-tests"))

    def test_a_sign_in_saved_after_the_first_sweep_is_ended_by_the_second(self):
        late = Client()
        late.force_login(self.member)
        phone = Client()
        phone.post(reverse("login"), {"username": "alice", "password": "pass-for-tests"})
        phone.post(reverse("login_verify"), {"code": code_for(self.device, 1)})

        end_other_sessions_again(self.member.pk, "a key that has since changed")

        self.assertNotIn(SESSION_KEY, late.session)
        self.assertIn(SESSION_KEY, phone.session)
        self.assertEqual(phone.get(reverse("settings")).status_code, 200)

    def test_a_borrowed_session_without_the_password_cannot_spend_the_owners_tries(self):
        for _ in range(12):
            self.client.post(reverse("two_factor_off"), {"password": "wrong", "code": "000000"})
        owner = Client()

        owner.post(reverse("login"), {"username": "alice", "password": "pass-for-tests"})
        answer = owner.post(reverse("login_verify"), {"code": code_for(self.device, 1)})

        self.assertEqual(answer.status_code, 302)
        self.assertIn(SESSION_KEY, owner.session)

    def test_turning_it_on_again_is_sent_back_to_settings(self):
        answer = self.client.get(reverse("two_factor_enrol"))

        self.assertRedirects(
            answer, reverse("settings") + "?tab=security", fetch_redirect_response=False
        )


class AdminTests(SimpleTestCase):
    def test_no_admin_panel_shows_a_members_secret_or_codes(self):
        self.assertFalse(admin.site.is_registered(TOTPDevice))
        self.assertFalse(admin.site.is_registered(StaticDevice))


class OwnAccountInTheAdminTests(TestCase):
    """What a staff session may not do to its own account, borrowed or not."""

    @classmethod
    def setUpTestData(cls):
        cls.root = get_user_model().objects.create_superuser("root", password="pass-for-tests")
        cls.member = get_user_model().objects.create_user("alice", password="pass-for-tests")

    def setUp(self):
        self.client.force_login(self.root)

    def test_ones_own_password_is_changed_on_the_sites_form_however_the_id_is_spelt(self):
        fullwidth = quote("".join(chr(0xFF10 + int(d)) for d in str(self.root.pk)))
        for spelling in (
            str(self.root.pk),
            f"0{self.root.pk}",
            f"%20{self.root.pk}",
            f"+{self.root.pk}",
            f"{self.root.pk}%20",
            fullwidth,
        ):
            with self.subTest(spelling=spelling):
                answer = self.client.post(
                    f"/admin/auth/user/{spelling}/password/",
                    {
                        "password1": "Th13f-chosen-pass",
                        "password2": "Th13f-chosen-pass",
                        "usable_password": "true",
                    },
                )

                self.assertRedirects(
                    answer, reverse("password_change"), fetch_redirect_response=False
                )
                self.root.refresh_from_db()
                self.assertTrue(self.root.check_password("pass-for-tests"))

    def test_somebody_elses_password_is_still_set_from_the_admin(self):
        answer = self.client.get(f"/admin/auth/user/{self.member.pk}/password/")

        self.assertEqual(answer.status_code, 200)

    def test_ones_own_name_and_standing_cannot_be_changed_there(self):
        page = self.client.get(f"/admin/auth/user/{self.root.pk}/change/")
        typed = page.context["adminform"].form.fields

        for name in ("username", "is_active", "is_staff", "is_superuser"):
            with self.subTest(field=name):
                self.assertNotIn(name, typed)

    def test_ones_own_account_cannot_be_deleted_there(self):
        answer = self.client.post(f"/admin/auth/user/{self.root.pk}/delete/", {"post": "yes"})

        self.assertEqual(answer.status_code, 403)
        self.assertTrue(get_user_model().objects.filter(pk=self.root.pk).exists())


class WrongCodeRetentionTests(TestCase):
    def test_wrong_codes_older_than_a_day_are_deleted_every_night(self):
        member = get_user_model().objects.create_user("alice", password="pass-for-tests")
        old = WrongAppCode.objects.create(user=member, at=timezone.now() - timedelta(days=2))
        recent = WrongAppCode.objects.create(user=member)

        self.assertEqual(forget_wrong_codes(), 1)

        self.assertFalse(WrongAppCode.objects.filter(pk=old.pk).exists())
        self.assertTrue(WrongAppCode.objects.filter(pk=recent.pk).exists())
        tasks = {entry["task"] for entry in settings.CELERY_BEAT_SCHEDULE.values()}
        self.assertIn("users.tasks.forget_wrong_codes", tasks)
        self.assertIn("moviebuff.tasks.clear_expired_sessions", tasks)
