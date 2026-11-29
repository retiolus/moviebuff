"""Signing in to Plex, choosing servers, and the worker that reads them, Plex faked."""

import datetime
import html
import re
from unittest.mock import patch
from urllib.parse import parse_qs

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from connectors.media_server import Refusal, ServerRefused, UnreachableServer
from connectors.plex_connector import SignInLapsed
from imports import plex, tasks
from imports.models import READ_DEADLINE, SIGN_IN_DEADLINE, ImportJob, PlexSignIn

A_MOVIE = {
    "ratingKey": "10",
    "type": "movie",
    "title": "Heat",
    "year": 1995,
    "viewCount": 1,
    "lastViewedAt": 1709413200,
    "Guid": [{"id": "tmdb://949"}],
}


PLEX_PAGE = reverse("bring_from", args=["plex"])
MONONOKE = "5d7768246f4521001ea988b4"

# Kept before any test stands in for it.
SCHEDULE_END = tasks.schedule_end


class FakeAccount:
    """Stands in for :class:`connectors.plex_connector.PlexAccount`."""

    token = "account-token"
    cut_short = False
    listed = [
        {"id": "srv1", "name": "Living room", "owned": True, "token": "t1", "addresses": ["a"]},
        {"id": "srv2", "name": "Friend", "owned": False, "token": "t2", "addresses": ["b"]},
    ]
    wished = [{"type": "movie", "title": "Ronin", "year": 1998}]
    made = []
    signed_out = []
    read_pins = set()

    def __init__(self, client_id, token="", *, device="", timeout=None):
        self.client_id = client_id
        self.given = token
        FakeAccount.made.append(self)

    def open_pin(self):
        return "4242", "abcdef"

    def pin_token(self, pin_id):
        # plex.tv hands the token over once and then forgets the PIN: asked
        # again, it answers 404, which is what the connector calls lapsed.
        if pin_id != "4242" or pin_id in FakeAccount.read_pins:
            raise SignInLapsed(Refusal.SIGN_IN_OVER)
        if FakeAccount.token:
            FakeAccount.read_pins.add(pin_id)
        return FakeAccount.token

    def servers(self):
        return [dict(server) for server in FakeAccount.listed]

    def watchlist(self):
        return list(FakeAccount.wished)

    def sign_out(self):
        FakeAccount.signed_out.append(self.given)

    def history(self):
        return [{"id": "h1", "date": "2026-11-11T13:47:10Z",
                 "item": {"id": "5d77682e7e9a3c0020c6b97b", "type": "movie",
                          "title": "The Machinist", "year": 2004}}]  # fmt: skip

    def ratings(self):
        return []

    def reviews(self):
        mononoke = {"id": MONONOKE, "type": "movie", "title": "Princess Mononoke", "year": 1997}
        return [{"id": "r1", "date": "2026-11-11T13:52:12Z", "rating": 10, "message": "Superb",
                 "spoiler": True, "item": mononoke}]  # fmt: skip

    def catalogue(self, plex_ids):
        FakeAccount.asked_about = list(plex_ids)
        return {MONONOKE: [{"id": "tmdb://128"}]}, None


def reading(server, client_id, *, history, budget):
    if server["id"] == "srv2":
        raise UnreachableServer(Refusal.NO_ANSWER, host="b.example")
    return {"movies": [A_MOVIE], "shows": [], "episodes": [], "history": [] if history else None}


class PlexTestCase(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user("member", password="secret")

    def setUp(self):
        cache.clear()
        FakeAccount.token = "account-token"
        FakeAccount.made = []
        FakeAccount.signed_out = []
        FakeAccount.read_pins = set()
        self.client.force_login(self.user)
        # The end of an abandoned sign-in is scheduled for later, which a test's
        # eager worker would otherwise run at once.
        for later in (
            patch.object(tasks, "schedule_end"),
            patch.object(tasks, "schedule_reading_end"),
        ):
            later.start()
            self.addCleanup(later.stop)
        for patcher in (
            patch.object(plex, "PlexAccount", FakeAccount),
            patch.object(plex, "read_server", side_effect=reading),
        ):
            self.read_server = patcher.start()
            self.addCleanup(patcher.stop)

    def opened(self, **fields):
        defaults = {"pin_id": "4242", "opened_at": timezone.now()}
        defaults.update(fields)
        return PlexSignIn.objects.update_or_create(user=self.user, defaults=defaults)[0]


class SignInTests(PlexTestCase):
    def test_the_member_is_sent_to_plex_to_approve_and_comes_back_here(self):
        # Not by a redirect: the settings page allows a form to lead only to this
        # site, and Chromium holds a redirect after a form to that too.
        response = self.client.post(reverse("import_plex_sign_in"))

        self.assertEqual(response.status_code, 200)
        address = re.search(r'http-equiv="refresh" content="0;url=([^"]+)"', response.text)
        self.assertIsNotNone(address)
        address = html.unescape(address.group(1))
        self.assertContains(response, f'href="{html.escape(address)}"')
        page, fragment = address.split("#?", 1)
        self.assertEqual(page, "https://app.plex.tv/auth")
        said = parse_qs(fragment)
        self.assertEqual(said["code"], ["abcdef"])
        self.assertEqual(said["clientID"], [plex.client_id_for(self.user)])
        self.assertEqual(said["forwardUrl"], ["http://testserver/imports/plex/back/"])
        self.assertEqual(PlexSignIn.objects.get(user=self.user).pin_id, "4242")
        # Ended even if the member approves it on Plex and never comes back.
        self.assertEqual(tasks.schedule_end.call_args.kwargs, {"last": True})

    def test_a_pin_the_browser_opened_is_kept_and_plex_is_not_asked(self):
        with patch.object(FakeAccount, "open_pin") as asked:
            response = self.client.post(
                reverse("import_plex_sign_in"),
                {"plex_pin": "5151", "plex_code": "il4rg44irjofombbp57jkwfo6"},
            )

        asked.assert_not_called()
        self.assertContains(response, "code=il4rg44irjofombbp57jkwfo6")
        self.assertEqual(PlexSignIn.objects.get(user=self.user).pin_id, "5151")

    def test_a_member_with_an_import_waiting_finishes_it_first(self):
        ImportJob.objects.create(user=self.user, source="letterboxd", state=ImportJob.REVIEW)

        response = self.client.post(reverse("import_plex_sign_in"))

        self.assertRedirects(response, PLEX_PAGE, fetch_redirect_response=False)
        self.assertFalse(PlexSignIn.objects.exists())

    def test_plex_out_of_reach_is_said_on_the_panel(self):
        away = UnreachableServer(Refusal.PLEX_AWAY)
        with patch.object(FakeAccount, "open_pin", side_effect=away):
            response = self.client.post(reverse("import_plex_sign_in"), follow=True)

        self.assertContains(response, "Plex could not be reached.")

    def test_pressing_without_end_is_budgeted(self):
        for _attempt in range(12):
            self.client.post(reverse("import_plex_sign_in"))

        self.assertLessEqual(len(FakeAccount.made), 10)

    def test_a_stranger_cannot_start_one(self):
        self.client.logout()

        response = self.client.post(reverse("import_plex_sign_in"))

        self.assertIn(reverse("login"), response.url)


class BackTests(PlexTestCase):
    def test_with_an_import_open_the_sign_in_is_ended_not_read(self):
        ImportJob.objects.create(user=self.user, source="letterboxd", state=ImportJob.REVIEW)
        for gesture in ("back", "read"):
            with self.subTest(gesture):
                FakeAccount.signed_out, FakeAccount.read_pins = [], set()
                self.opened(listed=gesture == "read", servers=[{"id": "srv1", "name": "Den"}])
                url = reverse(f"import_plex_{gesture}")
                send = self.client.get if gesture == "back" else self.client.post

                response = send(url, {"server": "srv1"})

                self.assertRedirects(response, PLEX_PAGE, fetch_redirect_response=False)
                sign_in = PlexSignIn.objects.get(user=self.user)
                self.assertEqual(
                    (sign_in.pin_id, sign_in.token, sign_in.started_at), ("", "", None)
                )
                self.assertEqual(FakeAccount.signed_out, ["account-token"])

    def test_the_servers_are_offered_and_kept_without_any_way_in(self):
        self.opened()

        response = self.client.get(reverse("import_plex_back"))

        self.assertContains(response, "Living room")
        self.assertContains(response, 'value="srv2"')
        kept = PlexSignIn.objects.get(user=self.user).servers
        self.assertEqual(
            kept,
            [
                {"id": "srv1", "name": "Living room", "owned": True},
                {"id": "srv2", "name": "Friend", "owned": False},
            ],
        )
        self.assertNotIn("t1", str(PlexSignIn.objects.values().get(user=self.user)))

    def test_before_the_member_approved_they_are_asked_to(self):
        self.opened()
        FakeAccount.token = ""

        response = self.client.get(reverse("import_plex_back"))

        self.assertContains(response, reverse("import_plex_back"))
        self.assertNotContains(response, 'name="server"')

    def test_a_sign_in_plex_forgot_is_started_again(self):
        self.opened(pin_id="1")

        response = self.client.get(reverse("import_plex_back"))

        self.assertEqual(response.status_code, 302)
        self.assertEqual(PlexSignIn.objects.get(user=self.user).pin_id, "")

    def test_a_sign_in_left_too_long_asks_nothing_of_plex(self):
        self.opened(opened_at=timezone.now() - datetime.timedelta(hours=1))

        response = self.client.get(reverse("import_plex_back"))

        self.assertEqual(response.status_code, 302)
        self.assertEqual(FakeAccount.made, [])


class ReadTests(PlexTestCase):
    def setUp(self):
        super().setUp()
        self.sign_in = self.opened(
            servers=[
                {"id": "srv1", "name": "Living room", "owned": True},
                {"id": "srv2", "name": "Friend", "owned": False},
            ],
            listed=True,
        )

    def post(self, data):
        with patch.object(tasks.pull_plex, "delay") as queued:
            response = self.client.post(reverse("import_plex_read"), data)
        return response, queued

    def test_only_a_server_the_account_listed_can_be_chosen(self):
        _response, queued = self.post({"server": ["srv1", "elsewhere"], "watchlist": "1"})

        self.sign_in.refresh_from_db()
        self.assertEqual(self.sign_in.chosen, ["srv1"])
        self.assertTrue(self.sign_in.watchlist)
        self.assertTrue(self.sign_in.is_reading)
        queued.assert_called_once_with(self.sign_in.pk)

    def test_choosing_nothing_reads_nothing(self):
        response, queued = self.post({})

        self.assertRedirects(response, reverse("import_plex_back"), fetch_redirect_response=False)
        queued.assert_not_called()

    def test_the_panel_says_a_reading_is_under_way(self):
        self.post({"server": ["srv1"]})

        response = self.client.get(PLEX_PAGE)

        self.assertContains(response, "Your Plex is being read")
        self.assertNotContains(response, reverse("import_plex_sign_in"))


class AccountReadTests(PlexTestCase):
    def test_what_was_marked_on_plex_itself_comes_across(self):
        self.client.post(reverse("import_plex_sign_in"))
        self.client.get(reverse("import_plex_back"))
        with patch.object(tasks, "queue_scan"):
            self.client.post(reverse("import_plex_read"), {"account": "1"})

        job = ImportJob.objects.get(user=self.user, source="plex")
        mononoke = job.items.get(title="Princess Mononoke")
        self.assertEqual(
            (mononoke.rating, mononoke.review, mononoke.spoiler), (5.0, "Superb", True)
        )
        self.assertEqual(mononoke.ids, {"tmdb": "128"})
        self.assertTrue(job.items.filter(title="The Machinist", shelf="watched").exists())
        self.assertIn("5d7768246f4521001ea988b4", FakeAccount.asked_about)

    def test_the_account_box_is_offered_ticked(self):
        self.client.post(reverse("import_plex_sign_in"))

        response = self.client.get(reverse("import_plex_back"))

        self.assertContains(response, 'name="account"')

    def test_an_account_that_would_not_answer_is_named(self):
        sign_in = self.opened(listed=True, chosen=[], watchlist=False, account=True,
                              token="account-token", started_at=timezone.now())  # fmt: skip
        with patch.object(FakeAccount, "history", side_effect=UnreachableServer(Refusal.PLEX_AWAY)):
            tasks.pull_plex(sign_in.pk)

        self.assertIn("history", PlexSignIn.objects.get(pk=sign_in.pk).error)


class WholeRoadTests(PlexTestCase):
    def test_back_from_plex_then_read_files_the_import(self):
        self.client.post(reverse("import_plex_sign_in"))
        self.client.get(reverse("import_plex_back"))
        with patch.object(tasks, "queue_scan"):
            self.client.post(reverse("import_plex_read"), {"server": ["srv1"], "watchlist": "1"})

        self.assertTrue(ImportJob.objects.filter(user=self.user, source="plex").exists())
        sign_in = PlexSignIn.objects.get(user=self.user)
        self.assertEqual((sign_in.error, sign_in.token), ("", ""))
        self.assertEqual(FakeAccount.signed_out, ["account-token"])

    def test_the_token_waits_on_the_row_only_until_the_worker_takes_it(self):
        self.client.post(reverse("import_plex_sign_in"))
        self.client.get(reverse("import_plex_back"))

        self.assertEqual(PlexSignIn.objects.get(user=self.user).token, "account-token")


class NothingReadTests(PlexTestCase):
    def test_a_watchlist_refused_says_it_was_the_watchlist(self):
        sign_in = self.opened(listed=True, chosen=[], watchlist=True, token="account-token",
                              started_at=timezone.now())  # fmt: skip
        refused = ServerRefused(400, Refusal.PLEX_REFUSED)
        with patch.object(FakeAccount, "watchlist", side_effect=refused):
            tasks.pull_plex(sign_in.pk)

        # The account was read, so an import is filed and says what was missed.
        said = ImportJob.objects.get(user=self.user).shortfall
        self.assertIn("Your watchlist could not be read", said)

    def test_lists_stopped_by_their_cap_say_they_were_only_partly_read(self):
        sign_in = self.opened(listed=True, chosen=[], watchlist=True, token="account-token",
                              started_at=timezone.now())  # fmt: skip

        def capped(account):
            account.cut_short = True
            return []

        with (
            patch.object(FakeAccount, "watchlist", capped),
            patch.object(FakeAccount, "history", capped),
        ):
            tasks.pull_plex(sign_in.pk)

        said = ImportJob.objects.get(user=self.user).shortfall
        self.assertIn("Your watchlist was only partly read", said)
        self.assertIn("ratings and reviews were only partly read", said)


class PullTests(PlexTestCase):
    def armed(self, chosen=("srv1",), watchlist=True):
        sign_in = self.opened(
            servers=[
                {"id": "srv1", "name": "Living room", "owned": True},
                {"id": "srv2", "name": "Friend", "owned": False},
            ],
            chosen=list(chosen),
            watchlist=watchlist,
            account=False,
            started_at=timezone.now(),
            token="account-token",
        )
        return sign_in

    def run_task(self, sign_in):
        with patch.object(tasks, "queue_scan") as scanned:
            tasks.pull_plex(sign_in.pk)
        return scanned

    def test_what_was_chosen_is_filed_as_an_import_and_the_token_ended(self):
        sign_in = self.armed()

        scanned = self.run_task(sign_in)

        job = ImportJob.objects.get(user=self.user)
        self.assertEqual(job.source, "plex")
        self.assertFalse(job.partial)
        self.assertEqual(sorted(job.items.values_list("title", flat=True)), ["Heat", "Ronin"])
        scanned.assert_called_once_with(job)
        # Ended at its deadline, counted from the claim, even if the worker dies holding the token.
        tasks.schedule_reading_end.assert_called_once()
        self.assertEqual(FakeAccount.signed_out, ["account-token"])
        sign_in.refresh_from_db()
        self.assertEqual((sign_in.pin_id, sign_in.error, sign_in.started_at), ("", "", None))
        self.assertTrue(self.read_server.call_args.kwargs["history"])

    def test_reading_again_names_each_title_as_before_so_choices_carry_over(self):
        self.run_task(self.armed())
        first = ImportJob.objects.get(user=self.user)
        first.state = ImportJob.DONE
        first.save(update_fields=["state"])

        self.run_task(self.armed())

        again = ImportJob.objects.exclude(pk=first.pk).get(user=self.user)
        refs = sorted(first.items.values_list("source_ref", flat=True))
        self.assertEqual(sorted(again.items.values_list("source_ref", flat=True)), refs)

    def test_a_server_that_could_not_be_read_is_named_and_the_rest_filed(self):
        sign_in = self.armed(chosen=("srv1", "srv2"))

        self.run_task(sign_in)

        job = ImportJob.objects.get(user=self.user)
        self.assertTrue(job.partial)
        # Said where the import is reviewed; the panel says nothing went wrong.
        review = self.client.get(reverse("import_review", args=[job.pk]))
        self.assertContains(review, "Friend could not be read")
        self.assertContains(review, "Nothing answered at b.example.")
        sign_in.refresh_from_db()
        self.assertEqual(sign_in.error, "")

    def test_nothing_read_at_all_files_nothing_and_says_why(self):
        sign_in = self.armed(chosen=("srv2",), watchlist=False)

        self.run_task(sign_in)

        self.assertFalse(ImportJob.objects.exists())
        sign_in.refresh_from_db()
        self.assertIn("Nothing answered at b.example.", sign_in.error)
        self.assertEqual(FakeAccount.signed_out, ["account-token"])

    def test_a_sign_in_plex_never_confirmed_reads_nothing(self):
        sign_in = self.armed()
        # Read was pressed, and Plex never handed a token over on the way back.
        PlexSignIn.objects.filter(pk=sign_in.pk).update(token="")

        self.run_task(sign_in)

        self.assertFalse(ImportJob.objects.exists())
        sign_in.refresh_from_db()
        self.assertIn("Sign in again", sign_in.error)

    def test_a_reading_whose_worker_died_is_ended_at_its_deadline(self):
        sign_in = self.armed()
        # The worker took the PIN, then died: the token is all that is left on the row.
        PlexSignIn.objects.filter(pk=sign_in.pk).update(pin_id="")
        sign_in.refresh_from_db()

        tasks.end_plex_reading(sign_in.pk, sign_in.started_at.isoformat())

        sign_in.refresh_from_db()
        self.assertEqual(FakeAccount.signed_out, ["account-token"])
        self.assertEqual((sign_in.token, sign_in.started_at), ("", None))
        self.assertIn("cut short", sign_in.error)

    def test_a_reading_its_worker_reached_only_past_the_deadline_is_ended(self):
        sign_in = self.armed()
        PlexSignIn.objects.filter(pk=sign_in.pk).update(
            started_at=timezone.now() - READ_DEADLINE - datetime.timedelta(minutes=1)
        )

        self.run_task(sign_in)

        self.read_server.assert_not_called()
        sign_in.refresh_from_db()
        self.assertEqual(FakeAccount.signed_out, ["account-token"])
        self.assertEqual((sign_in.token, sign_in.pin_id, sign_in.started_at), ("", "", None))
        self.assertIn("cut short", sign_in.error)

    def test_one_pin_is_read_with_once(self):
        sign_in = self.armed()
        self.run_task(sign_in)
        PlexSignIn.objects.filter(pk=sign_in.pk).update(started_at=timezone.now())

        self.run_task(sign_in)

        self.assertEqual(ImportJob.objects.count(), 1)
        sign_in.refresh_from_db()
        self.assertIsNotNone(sign_in.started_at)

    def test_a_member_held_back_has_nothing_read(self):
        sign_in = self.armed()
        with patch.object(tasks, "is_held_back", return_value=True):
            self.run_task(sign_in)

        self.read_server.assert_not_called()
        self.assertFalse(ImportJob.objects.exists())
        sign_in.refresh_from_db()
        self.assertEqual(sign_in.pin_id, "")

    def test_the_reason_is_written_in_the_members_language(self):
        self.user.userprofile.language = "fr"
        self.user.userprofile.save(update_fields=["language"])
        sign_in = self.armed(chosen=("srv2",), watchlist=False)

        self.run_task(sign_in)

        sign_in.refresh_from_db()
        self.assertIn("Friend n'a pas pu être lu", sign_in.error)


class UploadPickerTests(PlexTestCase):
    def test_a_reading_under_way_holds_back_any_other_import(self):
        self.opened(started_at=timezone.now())
        upload = SimpleUploadedFile("history.json", b'{"response": {"data": {"data": []}}}')

        response = self.client.post(
            reverse("import_start"), {"source": "tautulli", "export": upload}, follow=True
        )

        self.assertContains(response, "Your Plex is being read. Its import comes first.")
        self.assertFalse(ImportJob.objects.exists())

    def test_a_reading_after_an_import_is_shown_unfolded(self):
        ImportJob.objects.create(user=self.user, source="plex", state=ImportJob.DONE)
        for state in ({"started_at": timezone.now()}, {"error": "Plex refused it."}):
            with self.subTest(state):
                self.opened(**{"started_at": None, "error": "", **state})

                response = self.client.get(PLEX_PAGE)

                self.assertContains(response, '<details class="svc-fold mb-2" open>')

    def test_plex_is_never_offered_as_a_file(self):
        response = self.client.get(PLEX_PAGE)

        self.assertNotContains(response, 'name="source" value="plex"')
        self.assertContains(response, reverse("import_plex_sign_in"))


class TokenEndedTests(PlexTestCase):
    """The account token opens everything, so every road out of a sign-in ends it."""

    def listed(self, **fields):
        return self.opened(servers=[{"id": "srv1", "name": "Living room", "owned": True}],
                           listed=True, **fields)  # fmt: skip

    def test_giving_up_after_the_servers_were_listed_ends_the_token(self):
        self.listed()

        self.client.post(reverse("import_plex_cancel"))

        self.assertEqual(FakeAccount.signed_out, ["account-token"])
        self.assertEqual(PlexSignIn.objects.get(user=self.user).pin_id, "")

    def test_listing_the_servers_schedules_the_end_of_an_abandoned_sign_in(self):
        self.opened()
        with (
            patch.object(tasks, "schedule_end", SCHEDULE_END),
            patch.object(tasks.end_plex_sign_in, "apply_async") as scheduled,
        ):
            self.client.get(reverse("import_plex_back"))

        scheduled.assert_called_once()
        self.assertGreaterEqual(
            scheduled.call_args.kwargs["countdown"], SIGN_IN_DEADLINE.total_seconds()
        )

    def test_the_last_look_reads_on_until_the_member_approves(self):
        sign_in = self.opened()
        # Plex out of reach once, then approved on the fourth look, before it forgets the PIN.
        answers = iter(["", UnreachableServer(Refusal.PLEX_AWAY), "", "account-token"])

        def look(_self, _pin):
            answer = next(answers)
            if isinstance(answer, Exception):
                raise answer
            return answer

        with patch.object(FakeAccount, "pin_token", look):
            tasks.end_plex_sign_in.apply(args=(sign_in.pk, sign_in.opened_at.isoformat(), True))

        self.assertEqual(FakeAccount.signed_out, ["account-token"])
        self.assertEqual(PlexSignIn.objects.get(pk=sign_in.pk).token, "")

    def test_a_sign_in_left_alone_is_ended_when_its_time_is_up(self):
        sign_in = self.listed()

        tasks.end_plex_sign_in(sign_in.pk, sign_in.opened_at.isoformat())

        self.assertEqual(FakeAccount.signed_out, ["account-token"])

    def test_a_sign_in_read_or_opened_again_is_not_ended_by_an_old_schedule(self):
        sign_in = self.listed(started_at=timezone.now())
        tasks.end_plex_sign_in(sign_in.pk, sign_in.opened_at.isoformat())
        later = self.listed(opened_at=timezone.now() + datetime.timedelta(seconds=5))
        tasks.end_plex_sign_in(later.pk, sign_in.opened_at.isoformat())

        self.assertEqual(FakeAccount.signed_out, [])
        self.assertEqual(PlexSignIn.objects.get(user=self.user).pin_id, "4242")

    def test_a_member_held_back_has_the_token_ended(self):
        sign_in = self.listed(started_at=timezone.now(), token="account-token", chosen=["srv1"])
        with patch.object(tasks, "is_held_back", return_value=True):
            tasks.pull_plex(sign_in.pk)

        self.assertEqual(FakeAccount.signed_out, ["account-token"])

    def test_a_reading_the_broker_never_took_ends_the_token(self):
        self.listed()
        with patch.object(tasks.pull_plex, "delay", side_effect=OSError("no broker")):
            self.client.post(reverse("import_plex_read"), {"server": ["srv1"]})

        self.assertEqual(FakeAccount.signed_out, ["account-token"])


class SignInEdgeTests(PlexTestCase):
    def test_an_account_with_no_server_can_still_bring_its_watchlist(self):
        self.addCleanup(setattr, FakeAccount, "listed", FakeAccount.listed)
        FakeAccount.listed = []
        self.opened()
        self.client.get(reverse("import_plex_back"))

        with patch.object(tasks.pull_plex, "delay") as queued:
            self.client.post(reverse("import_plex_read"), {"watchlist": "1"})

        queued.assert_called_once()

    def test_a_worker_handed_a_sign_in_nobody_armed_reads_nothing(self):
        sign_in = self.opened(chosen=[], watchlist=True)

        tasks.pull_plex(sign_in.pk)

        self.assertEqual(FakeAccount.made, [])
        self.assertEqual(PlexSignIn.objects.get(pk=sign_in.pk).pin_id, "4242")

    def test_opening_a_sign_in_again_forgets_the_last_choices_and_ends_its_token(self):
        long_ago = timezone.now() - SIGN_IN_DEADLINE
        self.opened(chosen=["srv1"], watchlist=False, listed=True, token="old", opened_at=long_ago)

        self.client.post(reverse("import_plex_sign_in"))

        sign_in = PlexSignIn.objects.get(user=self.user)
        self.assertEqual((sign_in.chosen, sign_in.watchlist, sign_in.listed), ([], True, False))
        self.assertEqual((sign_in.pin_id, sign_in.token), ("4242", ""))
        self.assertIn("old", FakeAccount.signed_out)

    def test_a_sign_in_with_its_servers_listed_is_taken_up_again_not_replaced(self):
        self.opened(listed=True, token="account-token")

        response = self.client.post(reverse("import_plex_sign_in"))

        self.assertRedirects(response, reverse("import_plex_back"), fetch_redirect_response=False)
        self.assertEqual(len(FakeAccount.made), 0)

    def test_a_sign_in_given_up_or_never_approved_gives_way_to_a_new_one(self):
        for give_up in (False, True):
            with self.subTest(give_up=give_up):
                self.opened(listed=give_up, token="account-token" if give_up else "")
                if give_up:
                    # Its end still waiting in the queue: the member is not sent back to it.
                    with patch.object(tasks.end_plex_sign_in, "delay"):
                        self.client.post(reverse("import_plex_cancel"))

                response = self.client.post(reverse("import_plex_sign_in"))

                self.assertEqual(response.status_code, 200)
                self.assertTemplateUsed(response, "imports/plex_away.html")

    def test_a_reading_that_ends_after_another_import_began_files_nothing_twice(self):
        sign_in = self.opened(
            servers=[{"id": "srv1", "name": "Living room", "owned": True}],
            listed=True, chosen=["srv1"], started_at=timezone.now(), token="account-token",
        )  # fmt: skip
        ImportJob.objects.create(user=self.user, source="letterboxd", state=ImportJob.REVIEW)

        with patch.object(tasks, "queue_scan"):
            tasks.pull_plex(sign_in.pk)

        self.assertEqual(ImportJob.objects.count(), 1)
        self.assertIn("Finish or discard", PlexSignIn.objects.get(pk=sign_in.pk).error)

    def test_the_name_given_to_plex_says_nothing_about_the_account(self):
        import hashlib

        plain = hashlib.sha256(f"moviebuff-plex-{self.user.pk}".encode()).hexdigest()[:32]

        self.assertNotEqual(plex.client_id_for(self.user), plain)

    def test_a_server_read_only_in_part_is_named(self):
        def partly(server, client_id, *, history, budget):
            return {"movies": [A_MOVIE], "shows": [], "episodes": [], "history": None,
                    "cut_short": UnreachableServer(Refusal.TOO_SLOW)}  # fmt: skip

        self.read_server.side_effect = partly
        sign_in = self.opened(
            servers=[{"id": "srv1", "name": "Living room", "owned": True}],
            listed=True, chosen=["srv1"], started_at=timezone.now(), token="account-token",
        )  # fmt: skip

        with patch.object(tasks, "queue_scan"):
            tasks.pull_plex(sign_in.pk)

        job = ImportJob.objects.get(user=self.user)
        self.assertTrue(job.partial)
        self.assertIn("Living room was only partly read", job.shortfall)

    def test_an_old_run_ending_late_leaves_a_new_sign_in_alone(self):
        sign_in = self.opened(
            servers=[{"id": "srv1", "name": "Living room", "owned": True}],
            listed=True, chosen=["srv1"], started_at=timezone.now(), token="account-token",
        )  # fmt: skip

        def reopened(*args, **kwargs):
            PlexSignIn.objects.filter(pk=sign_in.pk).update(
                pin_id="7777", opened_at=timezone.now(), started_at=None
            )
            raise UnreachableServer(Refusal.TOO_SLOW)

        self.read_server.side_effect = reopened
        tasks.pull_plex(sign_in.pk)

        self.assertEqual(PlexSignIn.objects.get(pk=sign_in.pk).pin_id, "7777")
