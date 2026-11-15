"""A frozen or suspended member: what they cannot do, and what stops running in their name."""

from datetime import timedelta
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.messages import get_messages
from django.http import HttpResponse
from django.test import RequestFactory, TestCase, override_settings
from django.urls import path, reverse
from django.utils import timezone

from connections import ingest
from connections import tasks as connection_tasks
from connections.models import InboxEvent, MediaServerConnection
from connections.tests.test_ingest import THEIR_ACCOUNT, a_film, an_event
from imports import tasks as import_tasks
from imports.models import ImportJob
from lists.selectors import lists_due
from lists.services import OFF, QUIET
from lists.tests.test_publishing import ListsOnTheWire
from moviebuff.urls import urlpatterns as site_urls
from movies.models import Movie, Watched
from notifications.models import PushDevice
from notifications.services import reacted, remote_brief
from notifications.tasks import deliver_push, wake_devices
from notifications.tests.harness import a_member, a_peer, a_post
from users.middleware import profile_columns
from users.models import Restriction
from users.services_restrictions import restrict

BOB = "https://peer.example/users/bob"


def standing(request):
    return HttpResponse("standing")


# The page that tells a member where they stand is written elsewhere; the guard
# only needs its name to point at.
urlpatterns = [path("accounts/standing/", standing, name="account_standing"), *site_urls]


class MemberFixture(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user("held", password="pwd")
        self.client.force_login(self.user)

    def keep_back(self, restriction, ends_at=None):
        restrict(self.user, restriction=restriction, ends_at=ends_at)


@override_settings(ROOT_URLCONF="users.tests.test_member_restrictions")
class WriteGuardTests(MemberFixture):
    def refused(self, response):
        return [m.message for m in get_messages(response.wsgi_request)]

    def test_a_frozen_member_is_refused_a_write_and_sent_back_with_why(self):
        self.keep_back(Restriction.FROZEN)

        response = self.client.post(
            reverse("settings"), HTTP_REFERER="http://testserver/my-movies/"
        )

        self.assertRedirects(
            response, "http://testserver/my-movies/", fetch_redirect_response=False
        )
        self.assertIn("frozen", self.refused(response)[0])

    def test_a_referer_from_elsewhere_sends_home(self):
        self.keep_back(Restriction.FROZEN)

        response = self.client.post(
            reverse("settings"), HTTP_REFERER="https://elsewhere.example/page"
        )

        self.assertRedirects(response, reverse("home"), fetch_redirect_response=False)

    def test_a_frozen_member_can_still_read(self):
        self.keep_back(Restriction.FROZEN)

        self.assertEqual(self.client.get(reverse("settings")).status_code, 200)

    def test_what_a_frozen_member_may_still_do_goes_through(self):
        self.keep_back(Restriction.FROZEN)

        for name in ("set_language", "set_feed_own_posts", "forget_device", "logout"):
            with self.subTest(name=name):
                response = self.client.post(reverse(name), HTTP_REFERER="http://testserver/")

                self.assertNotIn("frozen", " ".join(self.refused(response)))

    def test_a_frozen_member_can_still_block_and_mute_but_a_suspended_one_cannot(self):
        names = ("block_account", "unblock_account", "mute_account", "unmute_account")
        for restriction, passes in ((Restriction.FROZEN, True), (Restriction.SUSPENDED, False)):
            self.keep_back(restriction)
            for name in names:
                with self.subTest(restriction=restriction, name=name):
                    response = self.client.post(reverse(name), HTTP_REFERER="http://testserver/")

                    if passes:
                        self.assertNotIn("frozen", " ".join(self.refused(response)))
                    else:
                        self.assertEqual(response.url, reverse("account_standing"))

    def test_a_htmx_write_is_answered_with_a_redirect_it_follows(self):
        self.keep_back(Restriction.FROZEN)

        response = self.client.post(reverse("settings"), HTTP_HX_REQUEST="true")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["HX-Redirect"], reverse("account_standing"))

    def test_a_suspended_member_reaches_only_their_notice(self):
        self.keep_back(Restriction.SUSPENDED, timezone.now() + timedelta(days=30))

        read = self.client.get(reverse("my_movies"))
        wrote = self.client.post(reverse("settings"))
        notice = self.client.get(reverse("account_standing"))
        left = self.client.post(reverse("logout"))

        self.assertRedirects(read, reverse("account_standing"), fetch_redirect_response=False)
        self.assertRedirects(wrote, reverse("account_standing"), fetch_redirect_response=False)
        self.assertEqual(notice.status_code, 200)
        self.assertNotEqual(left.url, reverse("account_standing"))

    def test_a_suspended_htmx_request_is_redirected_by_header(self):
        self.keep_back(Restriction.SUSPENDED, timezone.now() + timedelta(days=30))

        response = self.client.get(reverse("my_movies"), HTTP_HX_REQUEST="true")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["HX-Redirect"], reverse("account_standing"))

    def test_the_poll_every_page_carries_is_not_sent_to_itself(self):
        self.keep_back(Restriction.SUSPENDED, timezone.now() + timedelta(days=30))

        response = self.client.get(reverse("notification_count"), HTTP_HX_REQUEST="true")

        self.assertNotIn("HX-Redirect", response)

    def test_a_limited_member_is_not_guarded(self):
        self.keep_back(Restriction.LIMITED)

        response = self.client.post(reverse("settings"), {})

        self.assertNotIn("frozen", " ".join(self.refused(response)))

    def test_a_freeze_past_its_time_is_not_enforced(self):
        self.keep_back(Restriction.FROZEN, timezone.now() - timedelta(minutes=1))

        response = self.client.post(reverse("settings"), {})

        self.assertNotIn("frozen", " ".join(self.refused(response)))

    def test_a_suspension_past_its_time_is_still_enforced(self):
        self.keep_back(Restriction.SUSPENDED, timezone.now() - timedelta(minutes=1))

        response = self.client.get(reverse("my_movies"))

        self.assertRedirects(response, reverse("account_standing"), fetch_redirect_response=False)

    def test_the_profile_is_read_once_for_the_language_and_the_guard(self):
        request = RequestFactory().get("/")
        request.user = self.user

        with self.assertNumQueries(1):
            profile_columns(request)
            profile_columns(request)


class StandingDownTests(MemberFixture):
    def test_an_import_of_a_frozen_member_is_stopped_and_says_why(self):
        self.keep_back(Restriction.FROZEN)
        job = ImportJob.objects.create(user=self.user, source="letterboxd", total=1)

        with patch.object(import_tasks.services, "scan") as scan:
            import_tasks.scan_import(job.pk)

        scan.assert_not_called()
        job.refresh_from_db()
        self.assertEqual(job.state, ImportJob.FAILED)
        self.assertIn("moderators", job.last_error)

    def test_an_import_of_a_free_member_runs(self):
        job = ImportJob.objects.create(user=self.user, source="letterboxd", total=1)

        with patch.object(import_tasks.services, "scan", return_value=0) as scan:
            import_tasks.scan_import(job.pk)

        scan.assert_called_once()

    def test_the_media_server_event_of_a_suspended_member_is_stored_and_ignored(self):
        self.keep_back(Restriction.SUSPENDED, timezone.now() + timedelta(days=30))
        movie = Movie.objects.create(tmdb_id=603, title="The Matrix")
        connection = MediaServerConnection.objects.create(
            user=self.user, remote_user_id=THEIR_ACCOUNT, remote_user_name="Reader"
        )
        event = InboxEvent.objects.create(connection=connection, body=an_event("watched", a_film()))

        connection_tasks.process_event(event.pk)

        event.refresh_from_db()
        self.assertEqual(event.status, InboxEvent.IGNORED)
        self.assertIn("moderators", event.outcome)
        self.assertFalse(Watched.objects.filter(user=self.user, movie=movie).exists())

    def test_the_other_media_server_jobs_do_nothing_for_a_frozen_member(self):
        self.keep_back(Restriction.FROZEN)
        connection = MediaServerConnection.objects.create(user=self.user)

        with (
            patch.object(connection_tasks.links, "item_holding") as holding,
            patch.object(connection_tasks.preparing, "cross_what_waits") as crossing,
            patch.object(connection_tasks.services, "pull") as pull,
        ):
            connection_tasks.name_title(connection.pk, 1, 603)
            connection_tasks.cross_waiting(connection.pk)
            connection_tasks.pull_library(connection.pk)

        holding.assert_not_called()
        crossing.assert_not_called()
        pull.assert_not_called()
        connection.refresh_from_db()
        self.assertIn("moderators", connection.pull_error)

    def test_a_media_server_event_of_a_limited_member_is_read(self):
        self.keep_back(Restriction.LIMITED)
        connection = MediaServerConnection.objects.create(
            user=self.user, remote_user_id=THEIR_ACCOUNT, remote_user_name="Reader"
        )
        Movie.objects.create(tmdb_id=603, title="The Matrix")
        event = InboxEvent.objects.create(connection=connection, body=an_event("watched", a_film()))

        self.assertEqual(ingest.process(event).status, InboxEvent.PROCESSED)


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class ListsStandDownTests(ListsOnTheWire):
    def test_the_lists_of_a_frozen_or_suspended_owner_are_not_published(self):
        mine = self.lst
        self.stilled(mine)
        for restriction in (Restriction.FROZEN, Restriction.SUSPENDED):
            with self.subTest(restriction=restriction):
                restrict(self.alice, restriction=restriction, ends_at=None)

                due = lists_due(now=timezone.now(), quiet=QUIET)

                self.assertNotIn(mine.pk, due)
                self.assertEqual(self.publish(mine), OFF)

    def test_the_lists_of_a_limited_owner_are_published(self):
        self.stilled(self.lst)
        restrict(self.alice, restriction=Restriction.LIMITED)

        self.assertIn(self.lst.pk, lists_due(now=timezone.now(), quiet=QUIET))

    def test_a_freeze_past_its_time_no_longer_holds_lists_back(self):
        self.stilled(self.lst)
        restrict(
            self.alice, restriction=Restriction.FROZEN, ends_at=timezone.now() - timedelta(hours=1)
        )

        self.assertIn(self.lst.pk, lists_due(now=timezone.now(), quiet=QUIET))


@override_settings(
    WEBPUSH_ENABLED=True,
    WEBPUSH_PUBLIC_KEY="a-public-key",
    WEBPUSH_PRIVATE_KEY="a-private-key",
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class PushStandsDownTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.alice = a_member("alice", push_on_like=True)
        cls.note = a_post(cls.alice)
        cls.device = PushDevice.objects.create(
            user=cls.alice, endpoint="https://push.example/a", p256dh="pub", auth="secret"
        )
        cls.row = reacted("Like", cls.note, remote_brief(a_peer(BOB)), ap_id=f"{BOB}/likes/1")

    def test_a_suspended_member_is_sent_nothing(self):
        restrict(self.alice, restriction=Restriction.SUSPENDED)

        with patch("notifications.tasks.deliver_push.apply_async") as queued:
            self.assertEqual(wake_devices(self.row.pk), 0)
        with patch("notifications.tasks.webpush.deliver") as delivered:
            self.assertFalse(deliver_push(self.row.pk, self.device.pk))

        queued.assert_not_called()
        delivered.assert_not_called()

    def test_a_frozen_member_is_still_woken(self):
        restrict(self.alice, restriction=Restriction.FROZEN)

        with patch("notifications.tasks.deliver_push.apply_async"):
            self.assertEqual(wake_devices(self.row.pk), 1)
