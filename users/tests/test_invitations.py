"""The signed token that names the member who shares a sign-up link."""

from django.contrib.auth import get_user_model
from django.core import signing
from django.template import Context, Template
from django.test import TestCase

from users.invitations import username_in, via_token


class ViaTokenTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.member = get_user_model().objects.create_user(username="dora")

    def test_a_token_reads_back_as_its_member_s_username(self):
        self.assertEqual(username_in(via_token(self.member)), "dora")

    def test_anything_the_server_did_not_sign_names_nobody(self):
        token = via_token(self.member)
        forged = token[:-1] + ("A" if token[-1] != "A" else "B")
        for token in (
            forged,
            signing.Signer(salt="another.purpose").sign("dora"),
            "",
            "\x00",
            "x" * 10_000,
        ):
            with self.subTest(token=token[:40]):
                self.assertEqual(username_in(token), "")

    def test_the_filter_renders_the_same_token_as_the_function(self):
        rendered = Template("{% load sign_ups %}{{ m|via_token }}").render(
            Context({"m": self.member})
        )

        self.assertEqual(rendered, via_token(self.member))
