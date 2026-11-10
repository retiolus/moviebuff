"""Opening the calendar asks about its dates behind the reader, never during."""

from unittest.mock import patch

from django.contrib.auth.models import User
from django.core.cache import cache
from django.test import TestCase
from django.urls import reverse

from moviebuff.calendar_freshness import WARM_ON_OPEN, queue_warm


class QueueWarmTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user(username="alice", password="pw")
        cache.clear()

    def test_the_first_look_queues_one_pass(self):
        # The patch has to outlive the commit: the task is named inside a
        # callback that only runs as the block closes.
        with patch("moviebuff.tasks.warm_calendar_for.delay") as queued:
            with self.captureOnCommitCallbacks(execute=True):
                self.assertTrue(queue_warm(self.user))

        queued.assert_called_once_with(self.user.pk, WARM_ON_OPEN)

    def test_looking_again_within_the_cooldown_queues_nothing(self):
        # Reloading, or opening it on a phone and then on a laptop, must not be
        # two passes over the same shelves.
        with patch("moviebuff.tasks.warm_calendar_for.delay"):
            with self.captureOnCommitCallbacks(execute=True):
                queue_warm(self.user)

        with patch("moviebuff.tasks.warm_calendar_for.delay") as queued:
            with self.captureOnCommitCallbacks(execute=True):
                self.assertFalse(queue_warm(self.user))

        self.assertFalse(queued.called)

    def test_two_members_are_two_passes(self):
        bob = User.objects.create_user(username="bob", password="pw")

        with patch("moviebuff.tasks.warm_calendar_for.delay"):
            with self.captureOnCommitCallbacks(execute=True):
                self.assertTrue(queue_warm(self.user))
                self.assertTrue(queue_warm(bob))

    def test_nothing_is_queued_for_somebody_who_is_not_signed_in(self):
        from django.contrib.auth.models import AnonymousUser

        self.assertFalse(queue_warm(AnonymousUser()))


class OpeningTheCalendarTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user(username="alice", password="pw")

    def setUp(self):
        self.client.force_login(self.user)
        cache.clear()

    def test_opening_the_tab_queues_a_pass_and_waits_on_nothing(self):
        with patch("users.views.queue_warm") as queued:
            self.client.get(reverse("actor", args=["alice"]), {"tab": "calendar"})

        queued.assert_called_once()

    def test_no_other_tab_queues_one(self):
        with patch("users.views.queue_warm") as queued:
            self.client.get(reverse("actor", args=["alice"]), {"tab": "watchlist"})

        self.assertFalse(queued.called)

    def test_the_page_never_reaches_tmdb_itself(self):
        # A page that fetches is a page that waits on a third party, and this
        # one draws a whole shelf's worth of dates.
        with patch("connectors.tmdb_connector.TMDbConnector") as connector:
            self.client.get(reverse("actor", args=["alice"]), {"tab": "calendar"})

        self.assertFalse(connector.called)
