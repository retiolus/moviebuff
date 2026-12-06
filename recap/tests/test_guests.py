"""A visitor's recap before signing up: a hidden guest account, its limits, and its end."""

import datetime
import io
import re
import zipfile
from unittest.mock import Mock, patch
from urllib.parse import urlencode

from django.contrib.auth import get_user_model
from django.contrib.messages import get_messages
from django.core.cache import cache
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from connections.models import MediaServerConnection
from connections.tasks import pull_library
from connections.tests.test_backfill import AN_ADDRESS
from connections.tests.test_pairing import A_CODE, a_server
from fedi.utils import absolute_url
from imports import plex, services, tasks
from imports.matching import Match
from imports.models import ImportItem, ImportJob, PlexSignIn
from imports.tests.test_plex_flow import FakeAccount, PlexTestCase
from moderation.models import ModerationAction
from moderation.selectors_members import member_list
from moderation.services.local_endings import erase_due_suspensions
from movies.models import Movie, Watched
from users.invitations import SESSION_KEY, via_token
from users.models import GUEST_KEPT_FOR, Restriction, SignUpRequest, SignUpSettings
from users.services import accept, refuse

A_PASSPHRASE = "a long enough passphrase"
YEAR = timezone.localdate().year - 1
TITLES = ["Heat", "Alien", "Ran", "Jaws", "Up", "Her"]
HEADER = "Date,Name,Year,Letterboxd URI,Rating,Rewatch,Tags,Watched Date\n"


def an_export(titles=TITLES):
    rows = "".join(
        f"{YEAR}-12-01,{title},1990,https://boxd.it/{title},4,,,{YEAR}-0{n + 1}-10\n"
        for n, title in enumerate(titles)
    )
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as zf:
        zf.writestr("diary.csv", HEADER + rows)
    buffer.seek(0)
    buffer.name = "letterboxd.zip"
    return buffer


@override_settings(REGISTRATION_MODE="open")
class GuestRecapTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        # Read whole already: writing them asks TMDB nothing.
        cls.movies = {
            title: Movie.objects.create(tmdb_id=n + 1, title=title, last_updated=1)
            for n, title in enumerate(TITLES)
        }
        SignUpSettings.objects.create(pk=1, guest_recaps=True)

    def setUp(self):
        cache.clear()

    def send(self, keep=True, export=None, address="203.0.113.7"):
        matcher = Mock()
        matcher.match.side_effect = lambda entry: Match(
            movie=self.movies.get(entry.title), certain=True
        )
        data = {"source": "letterboxd", "export": export or an_export(), "visitor": "1"}
        if keep:
            data["keep"] = "on"
        with (
            patch("imports.services.Matcher", return_value=matcher),
            self.captureOnCommitCallbacks(execute=True),
        ):
            return self.client.post(reverse("import_start"), data, REMOTE_ADDR=address)

    def guest(self):
        return get_user_model().objects.filter(userprofile__restriction=Restriction.GUEST).first()

    def join(self, username="bob"):
        with self.captureOnCommitCallbacks(execute=True):
            return self.client.post(
                reverse("register"),
                {
                    "username": username,
                    "email": f"{username}@example.org",
                    "password1": A_PASSPHRASE,
                    "password2": A_PASSPHRASE,
                    "agree": "on",
                },
            )

    def test_the_door_is_shut_unless_the_moderators_open_it(self):
        for opened, status in ((False, 404), (True, 200)):
            with self.subTest(opened=opened):
                SignUpSettings.objects.filter(pk=1).update(guest_recaps=opened)
                self.assertEqual(self.client.get(reverse("guest_recap")).status_code, status)
                card = self.client.get(reverse("guest_recap_card"))
                self.assertEqual(card.status_code, status)
                self.assertEqual(
                    reverse("guest_recap") in self.client.get(reverse("home")).content.decode(),
                    opened,
                )
        # Open, the door is for search engines to find; a service's page is one of its variants.
        door = self.client.get(reverse("guest_recap")).content.decode()
        self.assertNotIn("noindex", door)
        self.assertIn('<meta name="description"', door)
        # A link to it shows its picture.
        picture = absolute_url(reverse("guest_recap_card"))
        self.assertIn(f'<meta property="og:image" content="{picture}">', door)
        self.assertTrue(card.content.startswith(b"\x89PNG"))
        self.assertContains(
            self.client.get(reverse("guest_recap"), {"service": "trakt"}), "noindex"
        )
        SignUpSettings.objects.filter(pk=1).update(guest_recaps=False)
        self.assertIn(reverse("login"), self.send().url)
        self.assertIsNone(self.guest())
        # Open, a member whose session ran out is asked to sign in, never made a guest.
        SignUpSettings.objects.filter(pk=1).update(guest_recaps=True)
        signed_out = self.client.post(
            reverse("import_start"), {"source": "letterboxd", "export": an_export(), "keep": "on"}
        )
        self.assertIn(reverse("login"), signed_out.url)
        self.assertIsNone(self.guest())

    def test_closed_sign_ups_shut_the_door(self):
        with override_settings(REGISTRATION_MODE="closed"):
            self.assertEqual(self.client.get(reverse("guest_recap")).status_code, 404)

    def test_a_visitor_reads_their_year_from_a_hidden_account_never_signed_into(self):
        response = self.send()

        self.assertRedirects(response, reverse("guest_recap_yours"))
        guest = self.guest()
        self.assertFalse(guest.is_active)
        self.assertFalse(guest.has_usable_password())
        self.assertFalse(guest.userprofile.fedi_enabled)
        self.assertAlmostEqual(
            guest.userprofile.restriction_ends_at,
            timezone.now() + GUEST_KEPT_FOR,
            delta=datetime.timedelta(minutes=1),
        )
        # What the scan ticked is written without a review.
        self.assertEqual(Watched.objects.filter(user=guest).count(), len(TITLES))
        self.assertNotIn(guest, member_list())
        page = self.client.get(reverse("guest_recap_yours"), {"year": YEAR})
        self.assertEqual(page.context["year"]["totals"]["films"], len(TITLES))
        self.assertNotIn("shelf", page.context["year"])
        self.assertFalse(page.wsgi_request.user.is_authenticated)

    def test_nothing_is_kept_without_the_visitors_word_and_a_wrong_file_costs_no_second_try(self):
        SignUpSettings.objects.filter(pk=1).update(guest_imports_per_address=1)
        refused = self.send(keep=False)
        self.assertContains(refused, "Tick the box to keep your history.", status_code=400)
        self.assertIsNone(self.guest())
        for _attempt in range(2):
            wrong = io.BytesIO(b"Name,Year\nHeat,1995")
            wrong.name = "ratings.csv"
            response = self.send(export=wrong)
            self.assertContains(response, "not a Letterboxd export", status_code=400)
            self.assertFalse(response.context["user"].is_authenticated)
        # One guest, made once: the right file still goes through within one import a day.
        self.assertRedirects(self.send(), reverse("guest_recap_yours"), target_status_code=200)
        self.assertEqual(
            get_user_model().objects.filter(userprofile__restriction=Restriction.GUEST).count(), 1
        )

    def test_imports_are_counted_by_address_and_for_the_whole_server(self):
        SignUpSettings.objects.filter(pk=1).update(
            guest_imports_per_address=1, guest_imports_per_day=2
        )
        for address, status in (("1", 302), ("1", 400), ("2", 302), ("3", 400)):
            self.client.cookies.clear()
            self.assertEqual(self.send(address=f"203.0.113.{address}").status_code, status)
        self.assertEqual(
            get_user_model().objects.filter(userprofile__restriction=Restriction.GUEST).count(), 2
        )

    def test_only_the_latest_titles_are_read_past_the_limit(self):
        SignUpSettings.objects.filter(pk=1).update(guest_titles=2)

        self.send()

        job = ImportJob.objects.get()
        self.assertEqual(job.total, 2)
        self.assertContains(self.client.get(reverse("guest_recap_yours")), job.shortfall)
        self.assertEqual(set(job.items.values_list("title", flat=True)), {TITLES[-1], TITLES[-2]})

    def test_signing_up_takes_the_history_over_and_erases_the_guest(self):
        self.send()
        guest = self.guest()

        response = self.join()

        member = get_user_model().objects.get(username="bob")
        year = urlencode({"next": f"{reverse('actor', args=['bob'])}?tab=year"})
        self.assertRedirects(response, f"{reverse('login')}?{year}")
        self.assertFalse(get_user_model().objects.filter(pk=guest.pk).exists())
        self.assertEqual(ImportJob.objects.get().user, member)
        self.assertEqual(Watched.objects.filter(user=member).count(), len(TITLES))
        self.assertTrue(member.is_active)

    @override_settings(ACTIVITYPUB_ENABLED=True, ACTIVITYPUB_DOMAIN="https://example.com")
    def test_a_friends_link_is_kept_from_their_recap_to_the_sign_up(self):
        friend = get_user_model().objects.create_user("camille", password="pwd")
        self.client.get(reverse("guest_recap"), {"via": via_token(friend)})
        self.send()

        self.join()

        member = get_user_model().objects.get(username="bob")
        self.assertEqual(member.userprofile.invited_by, friend)
        self.assertNotIn(SESSION_KEY, self.client.session)

    @override_settings(REGISTRATION_MODE="approval")
    def test_a_guest_waits_for_its_sign_up_and_ends_unnoticed_without_one(self):
        self.send()
        guest = self.guest()
        self.join()
        asked = SignUpRequest.objects.get(username="bob")
        self.assertEqual(asked.guest, guest)
        past_the_week = timezone.now() + GUEST_KEPT_FOR + datetime.timedelta(hours=1)

        erase_due_suspensions(now=past_the_week)

        self.assertTrue(get_user_model().objects.filter(pk=guest.pk).exists())
        with self.captureOnCommitCallbacks(execute=True):
            member = accept(asked)
        self.assertEqual(Watched.objects.filter(user=member).count(), len(TITLES))
        self.assertFalse(get_user_model().objects.filter(pk=guest.pk).exists())

        self.client.cookies.clear()
        self.send(address="203.0.113.9")
        erase_due_suspensions(now=past_the_week)
        self.assertIsNone(self.guest())
        self.assertFalse(ModerationAction.objects.exists())

    def test_a_sign_up_while_the_history_is_read_or_written_loses_none_of_it(self):
        with patch("imports.views.tasks.queue_scan"):
            self.send()
        self.join()
        member = get_user_model().objects.get(username="bob")
        job = ImportJob.objects.get()
        self.assertEqual((job.user, job.state), (member, ImportJob.SCANNING))

        matcher = Mock()
        matcher.match.side_effect = lambda entry: Match(
            movie=self.movies[entry.title], certain=True
        )
        with (
            patch("imports.services.Matcher", return_value=matcher),
            self.captureOnCommitCallbacks(execute=True),
        ):
            tasks.scan_import(job.pk)

        self.assertEqual(Watched.objects.filter(user=member).count(), len(TITLES))
        # A batch the worker read before the hand-over writes nothing in the guest's name.
        item = job.items.first()
        Watched.objects.filter(user=member).delete()
        ImportItem.objects.filter(pk=item.pk).update(state=ImportItem.MATCHED)
        services._apply_one(get_user_model()(pk=9999), item, job.source)
        self.assertFalse(Watched.objects.exists())

    @override_settings(REGISTRATION_MODE="approval")
    def test_an_erased_or_refused_guest_holds_nothing_back(self):
        self.send()
        self.join()
        self.client.post(reverse("guest_recap_erase"))
        asked = SignUpRequest.objects.get(username="bob")
        self.assertIsNone(asked.guest)

        self.client.cookies.clear()
        self.send(address="203.0.113.9")
        self.join("carol")
        refuse(SignUpRequest.objects.get(username="carol"))
        erase_due_suspensions(now=timezone.now() + GUEST_KEPT_FOR + datetime.timedelta(hours=1))
        self.assertIsNone(self.guest())

    def test_signing_in_to_an_account_brings_the_history_in(self):
        member = get_user_model().objects.create_user("carol", password=A_PASSPHRASE)
        self.send()
        guest = self.guest()

        with self.captureOnCommitCallbacks(execute=True):
            self.client.post(reverse("login"), {"username": "carol", "password": A_PASSPHRASE})

        self.assertFalse(get_user_model().objects.filter(pk=guest.pk).exists())
        self.assertEqual(Watched.objects.filter(user=member).count(), len(TITLES))

    def test_a_refused_file_behind_other_ways_unfolds_them(self):
        wrong = io.BytesIO(b"{}")
        wrong.name = "history.json"
        with patch("imports.services.Matcher"):
            response = self.client.post(
                reverse("import_start"),
                {"source": "tautulli", "export": wrong, "keep": "on", "visitor": "1"},
            )

        self.assertContains(response, '<details class="svc-fold" open', status_code=400)

    def test_a_failed_import_is_started_again_by_its_visitor(self):
        with patch("imports.views.tasks.queue_scan"):
            self.send()
        ImportJob.objects.update(state=ImportJob.FAILED, last_error="TMDB is out")
        self.assertContains(
            self.client.get(reverse("guest_recap_yours")),
            reverse("import_resume", args=[ImportJob.objects.get().pk]),
        )

        with patch("imports.views.tasks.queue_scan") as again:
            response = self.client.post(reverse("import_resume", args=[ImportJob.objects.get().pk]))

        again.assert_called_once()
        self.assertRedirects(response, reverse("guest_recap_yours"), fetch_redirect_response=False)

    def test_a_visitor_erases_their_history_at_once(self):
        self.send()

        response = self.client.post(reverse("guest_recap_erase"))

        self.assertRedirects(response, reverse("guest_recap"))
        self.assertIsNone(self.guest())
        self.assertFalse(Watched.objects.exists())
        self.assertRedirects(self.client.get(reverse("guest_recap_yours")), reverse("guest_recap"))


@override_settings(REGISTRATION_MODE="open")
class GuestPlexTests(PlexTestCase):
    """A visitor reads their Plex as a member does, as their guest account."""

    def setUp(self):
        super().setUp()
        self.client.logout()
        SignUpSettings.objects.update_or_create(pk=1, defaults={"guest_recaps": True})

    def test_a_visitor_signs_in_to_plex_and_their_reading_becomes_a_guest_import(self):
        refused = self.client.post(reverse("import_plex_sign_in"), {"visitor": "1"})
        self.assertIsNone(PlexSignIn.objects.exclude(user=self.user).first())
        self.assertContains(refused, "Tick the box", status_code=400)

        self.client.post(reverse("import_plex_sign_in"), {"keep": "on", "visitor": "1"})
        guest = get_user_model().objects.get(userprofile__restriction=Restriction.GUEST)
        self.assertTrue(PlexSignIn.objects.filter(user=guest).exists())
        self.assertContains(self.client.get(reverse("guest_recap")), "Plex")
        self.client.get(reverse("import_plex_back"))
        with patch.object(tasks, "queue_scan"):
            response = self.client.post(reverse("import_plex_read"), {"server": ["srv1"]})

        self.assertRedirects(
            response, f"{reverse('guest_recap')}?service=plex", fetch_redirect_response=False
        )
        job = ImportJob.objects.get(user=guest)
        self.assertTrue(job.unreviewed)
        self.assertRedirects(self.client.get(reverse("guest_recap")), reverse("guest_recap_yours"))

    def test_the_visitors_browser_opens_the_pin_under_the_client_their_guest_signs_in_as(self):
        # A PIN opened by this server makes Plex warn of another device signing in.
        page = self.client.get(reverse("guest_recap"), {"service": "plex"}).content.decode()
        client = re.search(r'data-plex-client="([0-9a-f]+)"', page)
        self.assertIsNotNone(client)

        with patch.object(FakeAccount, "open_pin") as asked:
            self.client.post(
                reverse("import_plex_sign_in"),
                {
                    "keep": "on",
                    "visitor": "1",
                    "plex_pin": "5151",
                    "plex_code": "il4rg44irjofombbp57jkwfo6",
                },
            )

        asked.assert_not_called()
        guest = get_user_model().objects.get(userprofile__restriction=Restriction.GUEST)
        self.assertEqual(plex.client_id_for(guest), client.group(1))
        self.assertEqual(PlexSignIn.objects.get(user=guest).pin_id, "5151")

    def test_a_sign_in_left_open_leaves_the_door_on_the_services(self):
        self.client.post(reverse("import_plex_sign_in"), {"keep": "on", "visitor": "1"})

        self.assertContains(
            self.client.get(reverse("guest_recap")), "Where do your movies come from?"
        )

    def test_back_from_plex_in_another_browser_lands_on_the_door(self):
        self.client.cookies.clear()

        self.assertRedirects(
            self.client.get(reverse("import_plex_back")),
            reverse("guest_recap"),
            target_status_code=200,
        )

    def test_erasing_a_guest_ends_its_plex_sign_in(self):
        self.client.post(reverse("import_plex_sign_in"), {"keep": "on", "visitor": "1"})

        with (
            patch.object(plex, "sign_out") as signed_out,
            self.captureOnCommitCallbacks(execute=True),
        ):
            self.client.post(reverse("guest_recap_erase"))

        signed_out.assert_called_once()
        self.assertFalse(PlexSignIn.objects.exclude(user=self.user).exists())


@override_settings(REGISTRATION_MODE="open")
class GuestJellyfinTests(TestCase):
    """A visitor brings their Jellyfin with a Quick Connect code, never linking it."""

    def setUp(self):
        cache.clear()
        SignUpSettings.objects.create(pk=1, guest_recaps=True)

    def start(self, then="pair", **extra):
        with (
            patch("connections.services.JellyfinConnector", return_value=a_server()),
            patch("connections.forms.safe_base_url", side_effect=lambda url: url),
        ):
            return self.client.post(
                reverse("connection_start", args=["jellyfin"]),
                {"then": then, "base_url": AN_ADDRESS, "visitor": "1", **extra},
            )

    def test_a_code_from_their_server_brings_the_library_to_a_guest(self):
        self.start()
        self.assertFalse(MediaServerConnection.objects.exists())

        self.start(keep="on")
        connection = MediaServerConnection.objects.get()
        self.assertEqual(connection.user.userprofile.restriction, Restriction.GUEST)
        page = self.client.get(reverse("guest_recap"), {"service": "jellyfin"})
        self.assertContains(page, A_CODE)
        # Drawn for a visitor, never as the account behind them.
        self.assertNotContains(page, reverse("logout"))
        with (
            patch("connections.services.JellyfinConnector", return_value=a_server()),
            patch("connections.views.tasks.queue_pull", return_value=True) as queued,
        ):
            self.client.post(reverse("connection_claim", args=[connection.pk]))
        queued.assert_called_once()
        # Read or not, the door shows the services: never a service on its own.
        self.assertContains(
            self.client.get(reverse("guest_recap")), "Where do your movies come from?"
        )
        with (
            patch("connections.services.JellyfinConnector", return_value=a_server()),
            patch("connections.tasks.import_tasks.queue_scan"),
        ):
            pull_library(connection.pk)

        self.assertTrue(ImportJob.objects.get(user=connection.user).unreviewed)
        # One history per try: the server is not read again, even once the first is written.
        ImportJob.objects.update(state=ImportJob.DONE)
        with patch("connections.views.tasks.queue_pull") as again:
            refused = self.start(then="pull", token="a-key", keep="on")
        again.assert_not_called()
        said = [str(message) for message in get_messages(refused.wsgi_request)]
        self.assertTrue(any("already here" in line for line in said), said)

    def test_a_missing_word_is_said_beside_the_box_with_the_address_kept(self):
        response = self.start()

        self.assertContains(response, "Tick the box to keep your history.", status_code=400)
        self.assertContains(response, AN_ADDRESS, status_code=400)
        # Once kept, the box stays on the page, ticked, and is asked again on every way in.
        self.start(keep="on")
        page = self.client.get(reverse("guest_recap"), {"service": "jellyfin"}).content.decode()
        self.assertRegex(page, r'name="keep" value="on" required checked')
        self.assertEqual(self.start().status_code, 400)

    def test_a_file_goes_through_while_a_code_waits_for_approval(self):
        self.start(keep="on")
        with patch("imports.views.tasks.queue_scan"):
            response = self.client.post(
                reverse("import_start"),
                {"source": "letterboxd", "export": an_export(), "keep": "on"},
            )

        self.assertRedirects(response, reverse("guest_recap_yours"), fetch_redirect_response=False)

    def test_a_guest_never_links_a_server(self):
        self.start(keep="on")

        self.assertEqual(self.start(then="bind").status_code, 404)
