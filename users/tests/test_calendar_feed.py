import datetime
from unittest import mock

from django.contrib import admin
from django.contrib.auth.models import User
from django.core.cache import cache
from django.test import Client, RequestFactory, TestCase
from django.urls import reverse
from django.utils import timezone

from movies.models import Movie, MovieRelease, Watchlist
from tv.models import TvEpisode, TvProgress, TvSeason, TvShow
from users.models import UserProfile


class CalendarFeedTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user(username="alice", password="pw")
        cls.soon = timezone.localdate() + datetime.timedelta(days=10)
        movie = Movie.objects.create(
            tmdb_id=1, title="Dune: Part Three", overview="", release_date=cls.soon
        )
        Watchlist.objects.create(user=cls.user, movie=movie)
        MovieRelease.objects.create(
            movie=movie, country="FR", kind=MovieRelease.CINEMA, day=cls.soon
        )
        show = TvShow.objects.create(tmdb_id=9, title="Severance")
        season = TvSeason.objects.create(show=show, season_number=3)
        TvProgress.objects.create(user=cls.user, show=show, state=TvProgress.WATCHING)
        TvEpisode.objects.create(
            season=season, episode_number=2, air_date=cls.soon, name="Cold Harbor"
        )
        UserProfile.objects.filter(user=cls.user).update(country="FR", language="en")

    def setUp(self):
        cache.clear()

    def _manage(self, action, **extra):
        self.client.force_login(self.user)
        return self.client.post(reverse("calendar_feed_manage"), {"action": action, **extra})

    def _address(self):
        token = UserProfile.objects.get(user=self.user).calendar_token
        return reverse("calendar_feed", args=[token])

    def _open(self):
        self._manage("open")
        self.client.logout()
        return self._address()

    def test_nothing_is_readable_until_the_member_asks_for_an_address(self):
        self.assertEqual(UserProfile.objects.get(user=self.user).calendar_token, "")

        response = self.client.get("/calendar/" + "a" * 43 + ".ics")

        self.assertEqual(response.status_code, 404)

    def test_the_feed_holds_the_calendar_as_all_day_events(self):
        address = self._open()

        response = self.client.get(address)

        self.assertEqual(response["Content-Type"], "text/calendar; charset=utf-8")
        body = response.content.decode()
        self.assertTrue(body.startswith("BEGIN:VCALENDAR\r\nVERSION:2.0\r\n"))
        self.assertEqual(body.count("BEGIN:VEVENT"), 2)
        self.assertIn(f"DTSTART;VALUE=DATE:{self.soon:%Y%m%d}\r\n", body)
        nextday = self.soon + datetime.timedelta(days=1)
        self.assertIn(f"DTEND;VALUE=DATE:{nextday:%Y%m%d}\r\n", body)
        self.assertIn("SUMMARY:Dune: Part Three · In cinemas\r\n", body)
        self.assertIn("SUMMARY:Severance · S03E02\r\n", body)
        self.assertIn("Cold Harbor", body)
        self.assertIn("🇫🇷 France", body)
        self.assertIn("URL:https://", body)
        self.assertNotIn("first anywhere", body)

    def test_two_reads_of_an_unchanged_calendar_are_the_same_file(self):
        address = self._open()

        first = self.client.get(address)
        second = self.client.get(address)

        self.assertEqual(first.content, second.content)
        self.assertEqual(first["ETag"], second["ETag"])
        self.assertIn("UID:movie-", first.content.decode())

    def test_a_calendar_app_that_holds_the_current_copy_gets_no_body(self):
        address = self._open()
        etag = self.client.get(address)["ETag"]

        again = self.client.get(address, headers={"if-none-match": etag})

        self.assertEqual(again.status_code, 304)
        self.assertEqual(again.content, b"")

    def test_the_titles_are_in_the_member_language(self):
        UserProfile.objects.filter(user=self.user).update(language="fr")
        address = self._open()

        response = self.client.get(address, headers={"accept-language": "en"})

        self.assertIn("SUMMARY:Dune: Part Three · Au cinéma\r\n", response.content.decode())
        self.assertEqual(response["Content-Language"], "fr")

    def test_today_is_the_member_s_own(self):
        # 05:00 UTC: already the 11th in Paris, still the 10th in Pago Pago.
        instant = datetime.datetime(2026, 12, 11, 5, tzinfo=datetime.UTC)
        day = datetime.date(2026, 12, 10)
        movie = Movie.objects.create(
            tmdb_id=2, title="Opening Night", overview="", release_date=day
        )
        Watchlist.objects.create(user=self.user, movie=movie)
        MovieRelease.objects.create(movie=movie, country="FR", kind=MovieRelease.CINEMA, day=day)
        address = self._open()
        for zone, shown in (("", False), ("Pacific/Pago_Pago", True)):
            with (
                self.subTest(zone=zone),
                mock.patch("django.utils.timezone.now", return_value=instant),
            ):
                UserProfile.objects.filter(user=self.user).update(time_zone=zone)
                body = self.client.get(address).content.decode()
                self.assertIs("Opening Night" in body, shown)
                self.assertIn("DTSTAMP:20261211T000000Z\r\n", body)

    def test_kinds_hidden_from_the_member_stay_out(self):
        Movie.objects.filter(tmdb_id=1).update(sensitive_categories=["erotica"])
        TvShow.objects.filter(tmdb_id=9).update(sensitive_categories=["hentai"])
        address = self._open()
        for chosen, shown in (({}, True), ({"erotica": "hidden"}, False)):
            with self.subTest(chosen=chosen):
                UserProfile.objects.filter(user=self.user).update(sensitive_titles=chosen)
                body = self.client.get(address).content.decode()
                self.assertIs("Dune" in body, shown)
                self.assertNotIn("Severance", body)

    def test_settings_decide_what_the_feed_holds_and_the_page_only_borrows(self):
        address = self._open()
        self.client.force_login(self.user)
        settings_page = reverse("settings") + "?tab=account"
        self.assertContains(self.client.get(settings_page), 'value="broadcast" checked')

        self.client.post(
            settings_page,
            {"calendar_choices_shown": "1", "release": ["cinema"], "shelf": ["watchlist"]},
        )
        picked = {"tab": "calendar", "picked": "1", "release": "broadcast", "shelf": "watching"}
        self.client.get(reverse("actor", args=["alice"]), picked)
        self.client.logout()

        body = self.client.get(address).content.decode()
        self.assertIn("Dune: Part Three · In cinemas", body)
        self.assertNotIn("Severance", body)

    def test_reading_it_queues_nothing_and_reaches_nowhere(self):
        address = self._open()
        refused = AssertionError("the feed reached out")

        with (
            mock.patch("requests.sessions.Session.request", side_effect=refused),
            mock.patch("celery.app.task.Task.apply_async", side_effect=refused),
            self.captureOnCommitCallbacks() as queued,
        ):
            response = self.client.get(address)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(queued, [])

    def test_with_no_country_set_the_language_decides_it(self):
        UserProfile.objects.filter(user=self.user).update(country="", language="fr")

        body = self.client.get(self._open()).content.decode()

        self.assertIn("🇫🇷", body)

    def test_each_member_has_events_of_their_own(self):
        body = self.client.get(self._open()).content.decode()

        self.assertIn(f"-{self.user.pk}@", body.split("UID:", 1)[1].split("\r\n", 1)[0])

    def test_a_calendar_app_reads_the_headers_alone_and_no_probe_is_refused_as_unauthorised(self):
        app = Client(enforce_csrf_checks=True)
        address = self._open()

        with self.assertNoLogs("django"):
            response = app.head(address)
            options = app.options(address)
            probes = [app.generic(method, address) for method in ("PROPFIND", "PUT", "POST")]

        self.assertEqual(response.status_code, 200)
        self.assertIn("ETag", response)
        self.assertEqual((options.status_code, options["Allow"]), (200, "GET, HEAD, OPTIONS"))
        for probe in probes:
            self.assertEqual((probe.status_code, probe["Allow"]), (405, "GET, HEAD, OPTIONS"))

    def test_a_new_address_retires_the_old_one(self):
        old = self._open()

        self._manage("open")
        new = self._address()

        self.assertNotEqual(old, new)
        self.assertEqual(self.client.get(old).status_code, 404)
        self.assertEqual(self.client.get(new).status_code, 200)

    def test_turning_it_off_leaves_no_address_that_answers(self):
        old = self._open()

        response = self._manage("close")

        self.assertRedirects(response, reverse("settings") + "?tab=account#calendar-feed")
        self.assertEqual(UserProfile.objects.get(user=self.user).calendar_token, "")
        self.assertEqual(self.client.get(old).status_code, 404)

    def test_a_hidden_or_closed_account_feed_answers_nobody(self):
        address = self._open()
        for restriction in ("suspended", "leaving"):
            with self.subTest(restriction=restriction), self.assertNoLogs("django.request"):
                UserProfile.objects.filter(user=self.user).update(restriction=restriction)
                self.assertEqual(self.client.get(address).status_code, 404)
        UserProfile.objects.filter(user=self.user).update(restriction="")
        User.objects.filter(pk=self.user.pk).update(is_active=False)

        self.assertEqual(self.client.get(address).status_code, 404)

    def test_a_calendar_app_that_asks_too_often_is_told_to_wait(self):
        address = self._open()

        with mock.patch("users.views_calendar.FEED_BUDGET", 2):
            self.client.get(address)
            self.client.get(address)
            refused = self.client.get(address)

        self.assertEqual(refused.status_code, 429)
        self.assertIn("Retry-After", refused)

    def test_a_refusal_never_writes_the_address_to_the_log(self):
        address = self._open()

        with (
            mock.patch("users.views_calendar.FEED_BUDGET", 0),
            self.assertNoLogs("django.request"),
            self.assertLogs("fedi", level="WARNING") as said,
        ):
            self.client.get(address)

        self.assertEqual(said.records[0].user, self.user.pk)

    def test_the_admin_neither_shows_nor_sets_the_address(self):
        profile_admin = admin.site._registry[UserProfile]
        request = RequestFactory().get("/")
        request.user = User.objects.create_superuser("root", "root@example.org", "pw")

        form = profile_admin.get_form(request)

        self.assertNotIn("calendar_token", form.base_fields)

    def test_the_address_is_kept_out_of_caches_and_indexes(self):
        response = self.client.get(self._open())

        self.assertIn("private", response["Cache-Control"])
        self.assertEqual(response["X-Robots-Tag"], "noindex")

    def test_managing_it_takes_a_signed_in_member_and_a_post(self):
        anonymous = self.client.post(reverse("calendar_feed_manage"), {"action": "open"})
        self.assertEqual(anonymous.status_code, 302)
        self.assertEqual(UserProfile.objects.get(user=self.user).calendar_token, "")

        self.client.force_login(self.user)
        self.assertEqual(self.client.get(reverse("calendar_feed_manage")).status_code, 405)

    def test_an_action_nobody_offers_changes_nothing(self):
        self._manage("open")
        token = UserProfile.objects.get(user=self.user).calendar_token

        self._manage("delete-everything")

        self.assertEqual(UserProfile.objects.get(user=self.user).calendar_token, token)

    def test_coming_back_never_leaves_the_site(self):
        response = self._manage("open", next="https://elsewhere.example/")

        self.assertRedirects(response, reverse("settings") + "?tab=account#calendar-feed")

    def test_settings_shows_the_address_once_there_is_one(self):
        self.client.force_login(self.user)
        settings_page = reverse("settings") + "?tab=account"
        self.assertContains(self.client.get(settings_page), "Create an address")

        self._manage("open")
        token = UserProfile.objects.get(user=self.user).calendar_token

        page = self.client.get(settings_page)
        self.assertContains(page, f"/calendar/{token}.ics")
        self.assertRegex(page.content.decode(), rf'href="webcals://[^"/]+/calendar/{token}\.ics"')
        self.assertContains(page, "cid=webcal%3A%2F%2F")
        refused = self.client.post(settings_page, {"website": "not an address"})
        self.assertContains(refused, f"/calendar/{token}.ics")

    def test_the_calendar_tab_points_to_where_it_is_subscribed_to(self):
        self.client.force_login(self.user)

        page = self.client.get(reverse("actor", args=["alice"]), {"tab": "calendar"})

        self.assertContains(page, "#calendar-feed")
