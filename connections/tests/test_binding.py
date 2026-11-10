"""Binding with a code that travels the other way, which is the only road home.

Every other way of connecting a media server in this project ends with this
server dialling that one: a key is typed in and a library is fetched, a Quick
Connect is opened and a token comes back. All of it assumes the member's server
can be reached from the internet, and most of them cannot — a Jellyfin on a home
network posts outward all day and answers nothing from outside. For those
members, and they are the majority, none of the roads above has ever worked.

This one asks nothing of their server at all. It mints a short code here, the
member types it into a plugin of ours running there, and that server spends it
for the address it should post to. No address is typed, no key is made, nobody
has to administer anything, and nothing is ever dialled.

What the tests below weigh is what that costs. The code is the whole of the
authentication on an address with no session and no CSRF, so it has to be
single-use against two servers spending it at once, dead after fifteen minutes,
silent about which of three ways it failed, and expensive to guess at.
"""

import json
from datetime import timedelta

from django.contrib.auth import get_user_model
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from connections import services
from connections.models import BIND_DEADLINE, CODE_ALPHABET, CODE_LENGTH, MediaServerConnection

PANEL = f"{reverse('settings')}?tab=connections"
CLAIM = reverse("plugin_claim")
THEIR_ACCOUNT = "3f2a1c9d4b5e6f708192a3b4c5d6e7f8"


def claiming(client, code, meta=None, **named):
    """Spend a code the way a member's own media server spends one."""
    body = {"code": code, "user_id": THEIR_ACCOUNT, "user_name": "casey"}
    body.update(named)
    return client.post(
        CLAIM,
        data=json.dumps(body),
        content_type="application/json",
        **(meta or {}),
    )


class TheCodeItselfTests(SimpleTestCase):
    def test_nothing_in_it_can_be_misread(self):
        # Somebody reads this off one screen and types it into another, so the
        # pairs that go wrong out loud are worth five characters of alphabet.
        for unreadable in "01IOL":
            self.assertNotIn(unreadable, CODE_ALPHABET)

    def test_it_is_long_enough_to_be_offered_to_the_open_internet(self):
        # A media server's own code is six, and is only ever shown to a machine
        # on the same network. This one is spent from anywhere.
        self.assertGreaterEqual(len(CODE_ALPHABET) ** CODE_LENGTH, 10**11)


class AskingForACodeTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user("member", password="pass-for-tests")

    def setUp(self):
        self.connection = services.connect(self.user)
        self.client.force_login(self.user)

    def test_a_member_is_shown_a_code_to_carry(self):
        answer = self.client.post(
            reverse("connection_bind", args=[self.connection.pk]), follow=True
        )

        self.connection.refresh_from_db()
        self.assertEqual(len(self.connection.bind_code), CODE_LENGTH)
        self.assertContains(answer, self.connection.bind_code)

    def test_asking_again_replaces_the_one_before(self):
        # A code read off a page left open yesterday must not still work, which
        # means minting rather than reissuing.
        services.open_binding(self.connection)
        first = self.connection.bind_code

        services.open_binding(self.connection)

        self.assertNotEqual(self.connection.bind_code, first)
        self.assertFalse(claiming(self.client, first).status_code == 200)

    def test_a_member_can_forget_a_code_they_are_not_going_to_use(self):
        services.open_binding(self.connection)

        self.client.post(reverse("connection_drop_code", args=[self.connection.pk]))

        self.connection.refresh_from_db()
        self.assertEqual(self.connection.bind_code, "")
        self.assertIsNone(self.connection.bind_code_at)

    def test_a_code_stops_being_worth_showing_once_it_has_gone_stale(self):
        services.open_binding(self.connection)
        self.assertTrue(self.connection.is_binding)

        MediaServerConnection.objects.filter(pk=self.connection.pk).update(
            bind_code_at=timezone.now() - BIND_DEADLINE - timedelta(seconds=1)
        )
        self.connection.refresh_from_db()

        self.assertFalse(self.connection.is_binding)


class SpendingTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user("member", password="pass-for-tests")

    def setUp(self):
        self.connection = services.connect(self.user)
        self.code = services.open_binding(self.connection)

    def test_a_server_is_handed_the_address_it_should_post_to(self):
        answer = claiming(self.client, self.code)

        self.assertEqual(answer.status_code, 200)
        given = answer.json()
        self.assertIn(self.connection.secret, given["hook_url"])
        self.assertTrue(given["hook_url"].startswith("http"))
        self.assertEqual(given["account"], "member")

    def test_spending_a_code_pairs_the_account_that_spent_it(self):
        # Which is what makes every later event judgeable: a household shares one
        # media server, and an event naming somebody else is refused from here on.
        claiming(self.client, self.code)

        self.connection.refresh_from_db()
        self.assertEqual(self.connection.remote_user_id, THEIR_ACCOUNT)
        self.assertEqual(self.connection.remote_user_name, "casey")

    def test_a_code_is_spent_once_and_never_twice(self):
        self.assertEqual(claiming(self.client, self.code).status_code, 200)

        self.assertEqual(claiming(self.client, self.code).status_code, 404)

    def test_the_code_is_gone_from_the_row_the_moment_it_is_spent(self):
        claiming(self.client, self.code)

        self.connection.refresh_from_db()
        self.assertEqual(self.connection.bind_code, "")
        self.assertIsNone(self.connection.bind_code_at)

    def test_a_code_that_has_gone_stale_is_no_longer_worth_anything(self):
        MediaServerConnection.objects.filter(pk=self.connection.pk).update(
            bind_code_at=timezone.now() - BIND_DEADLINE - timedelta(seconds=1)
        )

        self.assertEqual(claiming(self.client, self.code).status_code, 404)

    def test_it_is_read_however_the_member_typed_it(self):
        # Nobody holds the shift key for eight characters, and a code refused for
        # its case would be a code that is simply broken as far as anybody can see.
        self.assertEqual(claiming(self.client, f"  {self.code.lower()}  ").status_code, 200)


class SayingNothingTests(TestCase):
    """One answer for every way of failing, because the alternative is an oracle."""

    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user("member", password="pass-for-tests")

    def setUp(self):
        self.connection = services.connect(self.user)

    def test_a_code_nobody_ever_minted_answers_what_a_spent_one_answers(self):
        code = services.open_binding(self.connection)
        claiming(self.client, code)
        spent = claiming(self.client, code)

        invented = claiming(self.client, "ZZZZZZZZ")

        self.assertEqual(invented.status_code, spent.status_code)
        self.assertEqual(invented.json(), spent.json())

    def test_a_body_that_is_not_a_claim_is_refused_rather_than_raising(self):
        for body in (b"", b"not json", b"[]", b"null"):
            with self.subTest(body=body):
                answer = self.client.post(CLAIM, data=body, content_type="application/json")
                self.assertIn(answer.status_code, (400, 404))

    def test_guessing_is_bounded(self):
        # Eight hundred billion codes against a fifteen-minute window is already
        # out of reach; this is what stops that arithmetic being done at speed.
        from connections.views import BIND_RATELIMIT

        for _attempt in range(BIND_RATELIMIT):
            claiming(self.client, "ZZZZZZZZ")

        self.assertEqual(claiming(self.client, "ZZZZZZZZ").status_code, 429)

    @override_settings(TRUSTED_PROXIES=["127.0.0.1"])
    def test_a_guessing_server_does_not_spend_the_budget_of_the_next_one(self):
        # This is the only address here a stranger may call with nothing but a
        # code, and behind nginx its budget was one for the whole internet: a
        # member plugging in their Jellyfin could be refused because somebody
        # else on the network had already tried.
        from connections.views import BIND_RATELIMIT

        proxied = {"HTTP_X_FORWARDED_FOR": "203.0.113.7"}
        for _attempt in range(BIND_RATELIMIT):
            claiming(self.client, "ZZZZZZZZ", meta=proxied)

        elsewhere = claiming(self.client, "ZZZZZZZZ", meta={"HTTP_X_FORWARDED_FOR": "198.51.100.9"})

        self.assertEqual(claiming(self.client, "ZZZZZZZZ", meta=proxied).status_code, 429)
        self.assertEqual(elsewhere.status_code, 404)


class OwnershipTests(TestCase):
    """A code belongs to the member who asked for it, and to nobody else."""

    @classmethod
    def setUpTestData(cls):
        cls.owner = get_user_model().objects.create_user("owner", password="pass-for-tests")

    def setUp(self):
        self.connection = services.connect(self.owner)
        self.stranger = get_user_model().objects.create_user("stranger", password="pass-for-tests")

    def test_a_stranger_cannot_ask_for_a_code_on_somebody_elses_connection(self):
        self.client.force_login(self.stranger)

        answer = self.client.post(reverse("connection_bind", args=[self.connection.pk]))

        self.assertEqual(answer.status_code, 404)
        self.connection.refresh_from_db()
        self.assertEqual(self.connection.bind_code, "")

    def test_a_stranger_cannot_throw_away_somebody_elses_code(self):
        services.open_binding(self.connection)
        self.client.force_login(self.stranger)

        answer = self.client.post(reverse("connection_drop_code", args=[self.connection.pk]))

        self.assertEqual(answer.status_code, 404)
        self.connection.refresh_from_db()
        self.assertNotEqual(self.connection.bind_code, "")

    def test_signing_in_is_required_to_ask_for_one_at_all(self):
        answer = self.client.post(reverse("connection_bind", args=[self.connection.pk]))

        self.assertEqual(answer.status_code, 302)
