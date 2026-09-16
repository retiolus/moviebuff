"""The one button the remote-state panel offers, and where pressing it lands.

Nothing else refreshes a remote row on demand. The sweep runs on its own clock
and backs off further with every failure, so somebody administering this server
who is looking at a row that has been failing for a week has this action or
nothing. Two things are pinned: that it is drawn on the changelist at all, and
that pressing it reaches the refresher itself rather than some copy of the
function bound elsewhere.
"""

from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import TestCase
from django.urls import reverse

from fedi.models import FediRemoteState


class RemoteStateAdminTests(TestCase):
    def setUp(self):
        cache.clear()
        staff = get_user_model().objects.create_superuser(
            username="admin", email="a@example.com", password="pass-for-tests"
        )
        self.client.force_login(staff)
        # A row has to exist for the panel to offer any action: the changelist
        # draws the action form only once the query has counted something
        # (django/contrib/admin/views/main.py:339).
        self.state = FediRemoteState.objects.create(
            ap_id="https://ex.com/a", kind=FediRemoteState.ACTOR, host="ex.com"
        )
        self.url = reverse("admin:fedi_fediremotestate_changelist")

    def test_admin_refresh_action(self):
        # The name is patched on the service module, not on fedi.admin, because
        # the action imports it inside its own body: a binding in the admin
        # module is not what it reaches.
        with patch("fedi.services.refresher.refresh_actor") as refresh_actor:
            self.client.post(
                self.url,
                {"action": "refresh_now", "_selected_action": [self.state.pk]},
                follow=True,
            )

            refresh_actor.assert_called_once_with(self.state.ap_id)

    def test_admin_remote_state_changelist(self):
        answer = self.client.get(self.url)

        self.assertEqual(answer.status_code, 200)
        # The action's label goes through gettext like everything else on the
        # page, so it follows the language served — English under test. It used
        # to be a bare Python string, which read as French whatever was asked
        # for, including on a server serving nothing but English.
        self.assertIn("Refresh now", answer.content.decode())
