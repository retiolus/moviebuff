"""What the admin is allowed to draw of a connection, and what it must not.

A connection holds two things nobody administering this server has any business
reading. One is the secret in the hook address, which is the whole of that
address's authentication and would let whoever saw it write into a member's
diary. The other lives here for seconds at a time and is worse: the member's own
API key, on the row between the button they pressed and the worker that spends
it, opening a machine in their house that this server has nothing to do with.

Neither is refused by anything the admin does — a change form is built from every
editable column there is, so a field nobody thought about is a field printed into
an input with its value in it. That is the whole of what is pinned below, and it
is pinned against the form rather than against a list of field names, because the
list is what would go on being right while the page stopped being.
"""

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from connections import services
from connections.models import MediaServerConnection

AN_ADDRESS = "https://jellyfin.example.org"
A_KEY = "the-members-own-api-key"


class ChangeFormTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.member = get_user_model().objects.create_user("member", password="pass-for-tests")

    def setUp(self):
        self.connection = MediaServerConnection.objects.create(user=self.member)
        staff = get_user_model().objects.create_superuser(
            "staff", email="staff@example.org", password="pass-for-tests"
        )
        self.client.force_login(staff)

    def page(self):
        return self.client.get(
            reverse("admin:connections_mediaserverconnection_change", args=[self.connection.pk])
        )

    def test_a_members_armed_key_is_never_drawn_into_the_page(self):
        services.arm_backfill(self.connection, base_url=AN_ADDRESS, token=A_KEY)

        response = self.page()

        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, A_KEY)

    def test_a_pending_quick_connect_secret_is_never_drawn_into_the_page(self):
        """Traded for a token the moment the member approves: it opens their server."""
        MediaServerConnection.objects.filter(pk=self.connection.pk).update(
            pull_url=AN_ADDRESS, pull_code="ABC123", pull_secret="the-quick-connect-secret"
        )

        response = self.page()

        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, "the-quick-connect-secret")

    def test_a_live_bind_code_is_never_drawn_into_the_page(self):
        """Whoever holds it for its fifteen minutes is handed the hook address."""
        code = services.open_binding(self.connection)

        response = self.page()

        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, code)

    def test_no_code_can_be_saved_back_from_the_form(self):
        """A form opened before a code was spent would otherwise make it live again."""
        response = self.page()

        typed = response.context["adminform"].form.fields
        for name in ("pull_code", "pull_code_at", "bind_code", "bind_code_at"):
            with self.subTest(field=name):
                self.assertNotIn(name, typed)

    def test_the_secret_that_authenticates_the_hook_is_not_drawn_either(self):
        response = self.page()

        self.assertNotContains(response, self.connection.secret)

    def test_the_armed_state_is_read_rather_than_typed(self):
        # An address edited by hand here is an address this server would go and
        # dial on a member's behalf, and a stamp cleared by hand is a fetch the
        # panel stops saying anything about while it is still running.
        services.arm_backfill(self.connection, base_url=AN_ADDRESS, token=A_KEY)

        response = self.page()

        typed = response.context["adminform"].form.fields
        self.assertNotIn("pull_token", typed)
        self.assertNotIn("pull_url", typed)
        self.assertNotIn("pull_started_at", typed)
