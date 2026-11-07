"""The one button the remote-state panel offers, and where pressing it lands.

Nothing else refreshes a remote row on demand. The sweep runs on its own clock
and backs off further with every failure, so somebody administering this server
who is looking at a row that has been failing for a week has this action or
nothing. Pinned: that it is drawn on the changelist at all, and that pressing it
hands the reading to a worker instead of dialling the peer from the admin page.
"""

from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from fedi.models import FediRemoteState
from fedi.tasks import refresh_remote_states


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

    def test_admin_refresh_action_hands_the_reading_to_a_worker(self):
        """The peer may be down, and the admin page must not wait on it to answer."""
        with (
            patch("fedi.tasks.refresh_remote_states.delay") as worker,
            patch("fedi.services.refresher.refresh_actor") as refresh_actor,
        ):
            answer = self.client.post(
                self.url,
                {"action": "refresh_now", "_selected_action": [self.state.pk]},
                follow=True,
            )

        refresh_actor.assert_not_called()
        worker.assert_called_once_with([self.state.pk])
        self.assertContains(answer, "1 copy asked to be read again.")

    def test_admin_refresh_action_says_so_when_the_queue_does_not_answer(self):
        with patch("fedi.tasks.refresh_remote_states.delay", side_effect=OSError("down")):
            answer = self.client.post(
                self.url,
                {"action": "refresh_now", "_selected_action": [self.state.pk]},
                follow=True,
            )

        self.assertContains(answer, "the task queue did not answer")
        self.assertNotContains(answer, "asked to be read again")

    def test_the_rows_asked_for_are_read_whatever_else_is_due(self):
        """A backlog the sweep would read first does not take their place."""
        an_hour_ago = timezone.now() - timezone.timedelta(hours=1)
        for n in range(80):
            FediRemoteState.objects.create(
                ap_id=f"https://ex.com/r{n}",
                kind=FediRemoteState.REPLY,
                host="ex.com",
                next_retry_at=an_hour_ago,
            )
        self.state.next_retry_at = timezone.now() + timezone.timedelta(days=3)
        self.state.save(update_fields=["next_retry_at"])

        with (
            patch("fedi.services.refresher.refresh_actor", return_value={"ok": True}) as actor,
            patch("fedi.services.refresher.refresh_reply") as reply,
        ):
            refresh_remote_states([self.state.pk])

        actor.assert_called_once()
        self.assertEqual(actor.call_args.args, (self.state.ap_id,))
        reply.assert_not_called()

    def test_admin_remote_state_changelist(self):
        answer = self.client.get(self.url)

        self.assertEqual(answer.status_code, 200)
        # The action's label goes through gettext like everything else on the
        # page, so it follows the language served — English under test. It used
        # to be a bare Python string, which read as French whatever was asked
        # for, including on a server serving nothing but English.
        self.assertIn("Refresh now", answer.content.decode())

    def test_rows_past_their_hosts_budget_are_asked_for_again_once_it_has_room(self):
        """Nothing else would come back for them before some page set off a sweep."""
        others = [
            FediRemoteState.objects.create(
                ap_id=f"https://ex.com/r{n}", kind=FediRemoteState.REPLY, host="ex.com"
            )
            for n in range(3)
        ]
        picked = [self.state.pk, *(row.pk for row in others)]
        room = [(True, 0, 9), (True, 0, 8), (False, 6.2, 0), (False, 4.0, 0)]

        with (
            patch("fedi.services.host_budget.HOST_BUDGET.consume", side_effect=room),
            patch("fedi.services.refresher.refresh_actor", return_value={"ok": True}),
            patch("fedi.services.refresher.refresh_reply", return_value={"ok": True}),
            patch("fedi.tasks.refresh_remote_states.apply_async") as again,
        ):
            refresh_remote_states(picked)

        again.assert_called_once_with(args=[picked[2:]], countdown=7)

    def test_a_row_turned_away_is_not_held_as_read_a_moment_ago(self):
        """Its lock would otherwise make the second try skip it unread."""
        with (
            patch(
                "fedi.services.host_budget.HOST_BUDGET.consume",
                side_effect=[(False, 1.0, 0), (True, 0, 9)],
            ),
            patch("fedi.services.refresher.refresh_actor", return_value={"ok": True}) as actor,
            patch("fedi.tasks.refresh_remote_states.apply_async"),
        ):
            refresh_remote_states([self.state.pk])
            refresh_remote_states([self.state.pk])

        actor.assert_called_once()
