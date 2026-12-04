"""A visitor's recap before signing up: a hidden guest account, its limits, and its end."""

import datetime
import io
import zipfile
from unittest.mock import Mock, patch

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from imports import services, tasks
from imports.matching import Match
from imports.models import ImportItem, ImportJob
from moderation.models import ModerationAction
from moderation.selectors_members import member_list
from moderation.services.local_endings import erase_due_suspensions
from movies.models import Movie, Watched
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
        data = {"source": "letterboxd", "export": export or an_export()}
        if keep:
            data["keep"] = "on"
        with (
            patch("imports.services.Matcher", return_value=matcher),
            self.captureOnCommitCallbacks(execute=True),
        ):
            return self.client.post(reverse("guest_recap_send"), data, REMOTE_ADDR=address)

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
                self.assertEqual(
                    reverse("guest_recap") in self.client.get(reverse("home")).content.decode(),
                    opened,
                )
        SignUpSettings.objects.filter(pk=1).update(guest_recaps=False)
        self.assertEqual(self.send().status_code, 404)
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

    def test_nothing_is_kept_without_the_visitors_word_or_from_a_file_it_cannot_read(self):
        wrong = io.BytesIO(b"Name,Year\nHeat,1995")
        wrong.name = "ratings.csv"
        for keep, export in ((False, None), (True, wrong)):
            with self.subTest(keep=keep):
                self.assertEqual(self.send(keep=keep, export=export).status_code, 400)
                self.assertIsNone(self.guest())

    def test_imports_are_counted_by_address_and_for_the_whole_server(self):
        SignUpSettings.objects.filter(pk=1).update(
            guest_imports_per_address=1, guest_imports_per_day=2
        )
        self.assertEqual(self.send(address="203.0.113.7").status_code, 302)
        self.client.cookies.clear()
        self.assertEqual(self.send(address="203.0.113.7").status_code, 429)
        self.client.cookies.clear()
        self.assertEqual(self.send(address="203.0.113.8").status_code, 302)
        self.client.cookies.clear()
        self.assertEqual(self.send(address="203.0.113.9").status_code, 429)
        self.assertEqual(
            get_user_model().objects.filter(userprofile__restriction=Restriction.GUEST).count(), 2
        )

    def test_only_the_latest_titles_are_read_past_the_limit(self):
        SignUpSettings.objects.filter(pk=1).update(guest_titles=2)

        self.send()

        job = ImportJob.objects.get()
        self.assertEqual(job.total, 2)
        self.assertEqual(set(job.items.values_list("title", flat=True)), {TITLES[-1], TITLES[-2]})

    def test_signing_up_takes_the_history_over_and_erases_the_guest(self):
        self.send()
        guest = self.guest()

        response = self.join()

        self.assertRedirects(response, reverse("login"))
        member = get_user_model().objects.get(username="bob")
        self.assertFalse(get_user_model().objects.filter(pk=guest.pk).exists())
        self.assertEqual(ImportJob.objects.get().user, member)
        self.assertEqual(Watched.objects.filter(user=member).count(), len(TITLES))
        self.assertTrue(member.is_active)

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
        with patch("recap.guests.import_tasks.queue_scan"):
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

    def test_a_visitor_erases_their_history_at_once(self):
        self.send()

        response = self.client.post(reverse("guest_recap_erase"))

        self.assertRedirects(response, reverse("guest_recap"))
        self.assertIsNone(self.guest())
        self.assertFalse(Watched.objects.exists())
        self.assertRedirects(self.client.get(reverse("guest_recap_yours")), reverse("guest_recap"))
