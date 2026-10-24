"""A new account's name is one name however it is typed, and never the server's own."""

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings

from users.forms import RegisterForm


def sign_up(username):
    return RegisterForm(
        data={
            "username": username,
            "email": "x@example.org",
            "password1": "a long enough passphrase",
            "password2": "a long enough passphrase",
        }
    )


class SigningUpTests(TestCase):
    @override_settings(ACTIVITYPUB_DOMAIN="https://example.com")
    def test_nobody_takes_the_server_s_own_name_however_it_is_spelled(self):
        for name in ("Example.com", "\uff45xample.com"):
            with self.subTest(name=name):
                form = sign_up(name)

                self.assertFalse(form.is_valid())
                self.assertIn("username", form.errors)

    def test_a_taken_name_typed_in_other_characters_is_still_taken(self):
        get_user_model().objects.create_user(username="alice", password="pwd")

        form = sign_up("Ａlice")

        self.assertFalse(form.is_valid())
        self.assertIn("username", form.errors)
