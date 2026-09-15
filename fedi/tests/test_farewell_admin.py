"""The only place a farewell is ever drawn, and why it has to be somewhere.

A farewell outlives the account it is about — that is the whole point of the row
— so no profile, no member's settings and no queue page can show one. Until this
panel, a `Delete` stuck in the table was a delivery still owed to a peer that
nobody administering this server could see, name or clear.
"""

import json

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from fedi.models import FediFarewell


class FarewellAdminTests(TestCase):
    """Until a farewell is drawn somewhere, a stuck one is invisible by design.

    It is the one row here that outlives its account on purpose, so no profile,
    no queue page and no member's own settings can ever show it.
    """

    def setUp(self):
        staff = get_user_model().objects.create_superuser(
            username="admin", email="a@example.com", password="pass-for-tests"
        )
        self.client.force_login(staff)
        self.farewell = FediFarewell.objects.create(
            actor_id="https://example.com/users/alice",
            inbox="https://remote.example/inbox",
            body=json.dumps({"type": "Delete"}),
            headers={"Date": "Mon, 15 Sep 2026 06:00:00 GMT"},
        )

    def test_the_panel_lists_a_farewell_still_waiting(self):
        answer = self.client.get(reverse("admin:fedi_fedifarewell_changelist"))

        self.assertEqual(answer.status_code, 200)
        self.assertIn(self.farewell.inbox, answer.content.decode())

    def test_no_farewell_can_be_written_by_hand(self):
        """One built here would carry no signature, and could never be sent."""
        answer = self.client.get(reverse("admin:fedi_fedifarewell_add"))

        self.assertEqual(answer.status_code, 403)
