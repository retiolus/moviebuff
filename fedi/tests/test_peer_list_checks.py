"""A peer's list whose author nobody here follows is asked about again, never on a request.

Their server sends a ``Delete`` to their followers alone, so a list read off an
outbox, or kept after the last follow went, is otherwise shown as it was for good.
"""

from datetime import timedelta
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from fedi.audience import FOLLOWERS_AUDIENCE, PUBLIC_AUDIENCE
from fedi.models import (
    FediFollowing,
    FediRemoteActivity,
    FediRemoteActor,
    FediRemoteList,
    FediRemoteState,
)
from fedi.services import refresher
from fedi.services.remote_lists import LIST_CHECK_EVERY
from fedi.services.remote_sync import record_remote_activity
from fedi.swr import schedule_list_checks
from fedi.tests.peer_lists import BOB, item, list_post, note_url, work
from notifications.tests.harness import a_member

FETCH = "fedi.services.refresher._http_get_ap"


class Answered:
    """The response ``_http_get_ap`` hands back beside the status and the document."""

    headers: dict = {}
    signed_by = "https://example.com/actor"


@override_settings(ACTIVITYPUB_ENABLED=True, ACTIVITYPUB_DOMAIN="https://example.com")
class AskingAfterAListNobodyFollowsTests(TestCase):
    def setUp(self):
        cache.clear()
        # A refresh lock outlives its test by a minute.
        self.addCleanup(cache.clear)
        FediRemoteActor.objects.create(
            id=BOB, username="bob", host="remote.example", is_moviebuff=True
        )
        self.post = list_post(items=[item(work(1))])
        # As an outbox walk keeps it: nobody here follows Bob.
        record_remote_activity(BOB, self.post)

    def note(self, **changes):
        return {**self.post["object"], **changes}

    def check(self, status, document=None):
        with patch(FETCH, return_value=(status, document, Answered())) as fetched:
            result = refresher.refresh_list_note(note_url())
        return result, fetched

    def state(self):
        return FediRemoteState.objects.get(ap_id=note_url(), kind=FediRemoteState.NOTE)

    def test_a_list_taken_down_is_forgotten_with_its_post(self):
        for status, document in ((404, None), (410, None), (200, {"type": "Tombstone"})):
            with self.subTest(status=status):
                record_remote_activity(BOB, self.post)

                result, _ = self.check(status, document)

                self.assertTrue(result["deleted"])
                self.assertFalse(FediRemoteList.objects.exists())
                self.assertFalse(FediRemoteActivity.objects.exists())

    def test_the_post_is_asked_for_as_its_server_minted_it_signed_by_this_server(self):
        _, fetched = self.check(200, self.note())

        fetched.assert_called_once_with(f"{note_url()}/")

    def test_a_list_still_standing_stays_as_it_was(self):
        result, _ = self.check(200, self.note())

        self.assertTrue(result["ok"])
        row = FediRemoteList.objects.get()
        self.assertEqual(row.audience, PUBLIC_AUDIENCE)
        self.assertEqual(list(row.items.values_list("work_url", flat=True)), [work(1)])
        self.assertEqual(FediRemoteActivity.objects.count(), 1)
        self.assertIsNotNone(self.state().last_success_at)

    def test_a_list_narrowed_to_followers_is_narrowed_here(self):
        followers = [f"{BOB}/followers"]

        self.check(200, self.note(to=followers, cc=[]))

        self.assertEqual(FediRemoteList.objects.get().audience, FOLLOWERS_AUDIENCE)
        self.assertEqual(FediRemoteActivity.objects.get().audience, FOLLOWERS_AUDIENCE)

    def test_a_server_that_fails_keeps_the_list_and_is_asked_a_day_later(self):
        for status, document in ((500, None), (403, None), (200, self.note(id=note_url(2)))):
            with self.subTest(status=status):
                before = timezone.now()

                result, _ = self.check(status, document)

                self.assertFalse(result["ok"])
                self.assertTrue(FediRemoteList.objects.exists())
                self.assertGreaterEqual(self.state().next_retry_at, before + LIST_CHECK_EVERY)

    def test_the_check_is_written_down_before_the_post_is_asked_for(self):
        seen = []

        def killed(*args, **kwargs):
            seen.append(self.state().next_retry_at)
            raise SystemExit("the worker went down")

        before = timezone.now()
        with patch(FETCH, side_effect=killed), self.assertRaises(SystemExit):
            refresher.refresh_list_note(note_url())

        self.assertGreaterEqual(seen[0], before + LIST_CHECK_EVERY)
        self.assertGreaterEqual(self.state().last_checked_at, before)

    def test_a_list_whose_author_somebody_follows_is_left_to_their_delete(self):
        FediFollowing.objects.create(
            actor=a_member("alice").fediactor,
            remote_actor_id=f"{BOB}/",
            state=FediFollowing.ACCEPTED,
            follow_ap_id="https://example.com/users/alice/follows/bob",
        )
        FediRemoteState.objects.create(ap_id=note_url(), kind=FediRemoteState.NOTE, host="x")

        _, fetched = self.check(410)

        fetched.assert_not_called()
        self.assertTrue(FediRemoteList.objects.exists())
        self.assertFalse(FediRemoteState.objects.exists())

    def test_a_list_kept_for_fewer_than_everyone_is_never_asked_about(self):
        FediRemoteList.objects.update(audience=FOLLOWERS_AUDIENCE)
        FediRemoteState.objects.create(ap_id=note_url(), kind=FediRemoteState.NOTE, host="x")

        _, fetched = self.check(404)

        fetched.assert_not_called()
        self.assertTrue(FediRemoteList.objects.exists())
        self.assertTrue(FediRemoteActivity.objects.exists())
        self.assertFalse(FediRemoteState.objects.exists())

    def test_the_sweep_asks_after_a_list(self):
        state = FediRemoteState.objects.create(
            ap_id=note_url(),
            kind=FediRemoteState.NOTE,
            host="remote.example",
            next_retry_at=timezone.now() - timedelta(seconds=1),
        )

        with patch(FETCH, return_value=(410, None, Answered())):
            refresher.refresh_states([state])

        self.assertFalse(FediRemoteList.objects.exists())


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class DrawingAListNobodyFollowsTests(TestCase):
    def setUp(self):
        # Only a member's request may reach out (moviebuff.throttle.may_reach_out).
        self.client.force_login(get_user_model().objects.create_user(username="signed_in_reader"))
        cache.clear()
        self.addCleanup(cache.clear)
        FediRemoteActor.objects.create(
            id=BOB,
            username="bob",
            host="remote.example",
            is_moviebuff=True,
            last_synced_at=timezone.now(),
            outbox_complete=True,
        )
        record_remote_activity(BOB, list_post(items=[item(work(1))]))
        self.row = FediRemoteList.objects.get()
        self.profile = reverse("remote_profile", args=["remote.example", "bob"])

    def draw(self, url):
        with (
            patch("fedi.tasks._queue"),
            patch("socket.getaddrinfo", side_effect=AssertionError("resolved a host")) as resolved,
        ):
            self.assertEqual(self.client.get(url).status_code, 200)
        resolved.assert_not_called()

    def asked(self):
        return FediRemoteState.objects.filter(
            ap_id=note_url(), kind=FediRemoteState.NOTE, next_retry_at__isnull=False
        ).exists()

    def places(self):
        return {
            "its page": self.row.get_absolute_url(),
            "the Lists tab": f"{self.profile}?tab=lists",
            "a card": self.profile,
        }

    def test_each_place_a_list_is_drawn_asks_after_it_for_a_worker(self):
        for place, url in self.places().items():
            with self.subTest(place):
                FediRemoteState.objects.all().delete()
                cache.clear()

                self.draw(url)

                self.assertTrue(self.asked())

    def test_a_visitor_drawing_it_asks_nothing(self):
        self.client.logout()
        for place, url in self.places().items():
            with self.subTest(place):
                self.draw(url)

                self.assertFalse(self.asked())

    def test_a_list_asked_about_within_the_day_is_not_asked_again(self):
        FediRemoteState.objects.create(
            ap_id=note_url(),
            kind=FediRemoteState.NOTE,
            host="remote.example",
            last_checked_at=timezone.now() - timedelta(hours=1),
        )

        self.draw(self.row.get_absolute_url())

        self.assertFalse(self.asked())

    def test_a_list_asked_about_a_day_ago_is_asked_again(self):
        then = timezone.now() - LIST_CHECK_EVERY - timedelta(minutes=1)
        FediRemoteState.objects.create(
            ap_id=note_url(),
            kind=FediRemoteState.NOTE,
            host="remote.example",
            last_checked_at=then,
            last_success_at=then,
        )

        self.draw(self.row.get_absolute_url())

        self.assertTrue(self.asked())

    def test_a_list_kept_for_fewer_than_everyone_is_not_asked_about(self):
        self.row.audience = FOLLOWERS_AUDIENCE

        schedule_list_checks([self.row])

        self.assertFalse(FediRemoteState.objects.filter(kind=FediRemoteState.NOTE).exists())

    def test_a_list_whose_author_somebody_follows_is_not_asked_about(self):
        FediFollowing.objects.create(
            actor=a_member("alice").fediactor,
            remote_actor_id=f"{BOB}/",
            state=FediFollowing.ACCEPTED,
            follow_ap_id="https://example.com/users/alice/follows/bob",
        )

        self.draw(self.row.get_absolute_url())
        self.draw(f"{self.profile}?tab=lists")

        self.assertFalse(FediRemoteState.objects.filter(kind=FediRemoteState.NOTE).exists())
