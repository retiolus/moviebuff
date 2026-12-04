"""The archive a member asks for: what is in it, what never is, and who may fetch it."""

import csv
import io
import json
import os
import tempfile
import zipfile
from datetime import datetime, timedelta
from pathlib import Path

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from django_otp.plugins.otp_static.models import StaticDevice, StaticToken
from django_otp.plugins.otp_totp.models import TOTPDevice

from connections.models import MediaServerConnection
from fedi.models import (
    FediActivity,
    FediBlocking,
    FediFollower,
    FediFollowing,
    FediMute,
    FediReaction,
    FediReply,
    FediReport,
)
from imports.models import ImportJob
from lists.models import List, ListEntry, ListMember, Role
from moderation.models import AccountDecision, AccountNote, Appeal
from movies.models import Movie
from movies.tests.factories import logged, shelved
from notifications.models import Notification, PushDevice
from recap.models import Recap
from tv.models import TvEpisode, TvProgress, TvSeason, TvShow, TvWatchlist
from tv.tests.factories import logged_watch
from users.models import (
    EXPORT_EVERY,
    EXPORT_KEPT_FOR,
    AccountOrigin,
    DataExport,
    Restriction,
    SignUpRequest,
    UserProfile,
)
from users.services import erase_account
from users.services_exports import drop_old_exports
from users.services_restrictions import restrict
from users.tasks import build_data_export, forget_old_exports

User = get_user_model()

HOOK_SECRET_NOTE = "the-hook-secret-must-not-leave"
PULL_TOKEN = "pull-token-must-not-leave"
IP_ADDRESS = "203.0.113.77"
STAFF_NOTE = "staff-note-must-not-leave"
PUSH_ENDPOINT = "https://push.example/send/endpoint-must-not-leave"
PUSH_KEY = "push-key-must-not-leave"
MODERATOR = "moderator-name-must-not-leave"


def note_activity(actor, kind, uuid, **extra):
    note_id = f"https://localhost:8000/notes/{uuid}"
    return FediActivity.objects.create(
        actor=actor,
        ap_id=f"{note_id}/activity",
        type=kind,
        payload={
            "id": f"{note_id}/activity",
            "type": kind,
            "actor": actor.actor_id,
            "updated": "2026-02-02T10:00:00Z",
            "object": {
                "id": note_id,
                "type": "Note",
                "content": f"words {uuid}",
                "updated": "2026-02-02T10:00:00Z",
            },
        },
        **extra,
    )


class ArchiveCase(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user(
            "ada", password="correct-horse-battery", email="ada@example.test"
        )
        cls.other = User.objects.create_user("grace", password="pw-for-grace-123")
        UserProfile.objects.filter(user=cls.user).update(
            display_name="Ada L.", summary="Cinema.", language="en", push_on_like=True
        )
        cls.actor = cls.user.fediactor
        cls.make_films()
        cls.make_series()
        cls.make_lists()
        cls.make_social()
        cls.make_secrets()

    @classmethod
    def make_films(cls):
        cls.heat = Movie.objects.create(
            tmdb_id=949,
            title="Heat",
            overview="",
            tmdb_poster_path="",
            imdb_id="tt0113277",
            release_date=datetime(1995, 12, 15).date(),
        )
        cls.alien = Movie.objects.create(
            tmdb_id=348,
            title="=Alien",
            overview="",
            tmdb_poster_path="",
            release_date=datetime(1979, 5, 25).date(),
        )
        cls.dune = Movie.objects.create(tmdb_id=1, title="Dune", overview="", tmdb_poster_path="")
        day = timezone.make_aware(datetime(2024, 3, 1))
        logged(
            user=cls.user,
            movie=cls.heat,
            watched_date=day,
            rating=3.5,
            review="Cold and great.",
            spoiler=True,
        )
        logged(user=cls.user, movie=cls.heat, watched_date=day + timedelta(days=9), rating=4.26)
        logged(user=cls.user, movie=cls.alien, watched_date=day, rating=0.0)
        cls.taken_back = logged(
            user=cls.user,
            movie=cls.dune,
            watched_date=day,
            rating=5.0,
            removed_at=timezone.now(),
        )
        logged(user=cls.other, movie=cls.heat, watched_date=day, rating=1.0)
        shelved(user=cls.user, movie=cls.dune)
        shelved(user=cls.user, movie=cls.alien, removed_at=timezone.now())

    @classmethod
    def make_series(cls):
        cls.show = TvShow.objects.create(tmdb_id=99, title="Twin Peaks", overview="")
        season = TvSeason.objects.create(show=cls.show, season_number=1, name="Season 1")
        cls.episode = TvEpisode.objects.create(season=season, episode_number=2, name="Zen")
        logged_watch(
            user=cls.user,
            episode=cls.episode,
            watched_date=timezone.now(),
            rating=4.0,
            review="Owls.",
        )
        TvWatchlist.objects.create(user=cls.user, show=cls.show)
        lost = TvShow.objects.create(tmdb_id=100, title="Lost", overview="")
        TvProgress.objects.create(user=cls.user, show=lost, state="dropped")

    @classmethod
    def make_lists(cls):
        mine = List.objects.create(owner=cls.user, title="Heists", description="Robberies")
        ListEntry.objects.create(list=mine, movie=cls.heat, note="Best one", position=1)
        ListEntry.objects.create(list=mine, show=cls.show, position=2)
        ListMember.objects.create(list=mine, user=cls.other, role=Role.EDITOR)
        theirs = List.objects.create(owner=cls.other, title="Space")
        ListMember.objects.create(list=theirs, user=cls.user, role=Role.VIEWER)

    @classmethod
    def make_social(cls):
        peer = "https://remote.example/users/peer"
        FediFollowing.objects.create(actor=cls.actor, remote_actor_id=peer, state="accepted")
        FediFollower.objects.create(
            actor=cls.actor, remote_actor_id=f"{peer}2", inbox=f"{peer}2/inbox", state="accepted"
        )
        FediBlocking.objects.create(actor=cls.actor, remote_actor_id=f"{peer}3")
        FediMute.objects.create(actor=cls.actor, remote_actor_id=f"{peer}4")
        FediReaction.objects.create(
            actor=cls.actor,
            kind="Like",
            object_id="https://remote.example/notes/1",
            ap_id="https://localhost:8000/likes/1",
        )
        FediReply.objects.create(
            ap_id="https://localhost:8000/replies/1",
            parent_note_id="https://remote.example/n/2",
            author_actor_id=cls.actor.actor_id,
            content_html="<p>My answer</p>",
            published=timezone.now(),
        )
        FediReply.objects.create(
            ap_id="https://remote.example/replies/9",
            parent_note_id="https://localhost:8000/n",
            author_actor_id=f"{peer}",
            content_html="<p>Not mine</p>",
            published=timezone.now(),
        )
        cls.first = note_activity(cls.actor, "Create", "one")
        cls.edited = note_activity(cls.actor, "Update", "two")
        note_activity(cls.actor, "Create", "gone", deleted_at=timezone.now())
        note_activity(cls.actor, "Delete", "withdrawn")
        note_activity(cls.other.fediactor, "Create", "somebody-elses")

    @classmethod
    def make_secrets(cls):
        MediaServerConnection.objects.create(
            user=cls.user,
            label="Living room",
            remote_user_name="ada-jf",
            record_plays=False,
            pull_url="https://jelly.internal/",
            pull_token=PULL_TOKEN,
            pull_secret="pull-secret",
            bind_code="BINDCODE",
        )
        cls.hook_secret = MediaServerConnection.objects.get(user=cls.user).secret
        ImportJob.objects.create(
            user=cls.user,
            source="letterboxd",
            state="done",
            filename="export.zip",
            total=12,
            stats={"applied": 12},
        )
        report = FediReport.objects.create(
            reporter=cls.user,
            ap_id="https://localhost:8000/flags/1",
            category="spam",
            comment="Looked like spam",
            account="https://remote.example/users/spammer",
        )
        FediReport.objects.create(
            origin="member",
            ap_id="https://localhost:8000/flags/2",
            account=cls.actor.actor_id,
            comment="Reported about ada",
        )
        decision = AccountDecision.objects.create(
            member=cls.user,
            username="ada",
            kind="warn",
            reason="Be kind",
            by_label=MODERATOR,
            rules=[{"id": 1, "text": "No insults"}],
            report=report,
        )
        Appeal.objects.create(
            decision=decision,
            text="I was kind",
            state="rejected",
            answered_at=timezone.now(),
            answered_by_label=MODERATOR,
            answer="Still no",
        )
        AccountNote.objects.create(actor_id=cls.actor.actor_id, text=STAFF_NOTE, by_label=MODERATOR)
        AccountOrigin.objects.create(user_id=cls.user.pk, username="ada", ip=IP_ADDRESS)
        SignUpRequest.objects.create(
            username="pending", email="p@example.test", password="x", client_ip=IP_ADDRESS
        )
        PushDevice.objects.create(
            user=cls.user, endpoint=PUSH_ENDPOINT, p256dh=PUSH_KEY, auth=PUSH_KEY
        )
        TOTPDevice.objects.create(user=cls.user, name="app", confirmed=True)
        StaticToken.objects.create(
            device=StaticDevice.objects.create(user=cls.user, name="b"),
            token="BKCODELEAK123",
        )

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.dir = Path(folder.name)
        override = override_settings(EXPORT_DIR=self.dir)
        override.enable()
        self.addCleanup(override.disable)

    def build(self, user=None) -> DataExport:
        export = DataExport.objects.create(user=user or self.user)
        with self.captureOnCommitCallbacks(execute=True):
            self.assertTrue(build_data_export(export.pk))
        return DataExport.objects.get(pk=export.pk)

    def archive(self) -> zipfile.ZipFile:
        export = self.build()
        return zipfile.ZipFile(export.path)

    @staticmethod
    def read_json(archive, name):
        return json.loads(archive.read(name))

    @staticmethod
    def read_csv(archive, name):
        text = archive.read(name).decode("utf-8")
        return list(csv.DictReader(io.StringIO(text)))


class ArchiveContentTests(ArchiveCase):
    def test_every_file_is_there(self):
        names = set(self.archive().namelist())
        self.assertEqual(
            names,
            {
                "README.txt",
                "account.json",
                "films.json",
                "series.json",
                "lists.json",
                "recaps.json",
                "social.json",
                "interactions.json",
                "connections.json",
                "moderation.json",
                "outbox.json",
                "letterboxd/diary.csv",
                "letterboxd/watched.csv",
                "letterboxd/ratings.csv",
                "letterboxd/reviews.csv",
                "letterboxd/watchlist.csv",
            },
        )

    def test_the_account(self):
        account = self.read_json(self.archive(), "account.json")
        self.assertEqual(account["username"], "ada")
        self.assertEqual(account["email"], "ada@example.test")
        self.assertEqual(account["activitypub_id"], self.actor.actor_id)
        self.assertIn("last_seen_on", account)
        self.assertEqual(account["profile"]["display_name"], "Ada L.")
        self.assertIs(account["settings"]["push_on_like"], True)
        self.assertIs(account["settings"]["push_on_boost"], False)
        self.assertIs(account["settings"]["swipes_tabs"], True)
        self.assertIs(account["settings"]["feed_shows_other_topics"], False)
        self.assertIn("default_visibility", account["settings"])

    def test_the_films_with_the_viewings_taken_back(self):
        films = self.read_json(self.archive(), "films.json")
        viewings = films["viewings"]
        self.assertEqual(len(viewings), 4)
        self.assertEqual(
            sorted(v["film"]["title"] for v in viewings), ["=Alien", "Dune", "Heat", "Heat"]
        )
        heat = next(v for v in viewings if v["review"])
        self.assertEqual(
            heat["film"], {"title": "Heat", "year": 1995, "tmdb_id": 949, "imdb_id": "tt0113277"}
        )
        self.assertEqual((heat["rating"], heat["spoiler"]), (3.5, True))
        dune = next(v for v in viewings if v["film"]["title"] == "Dune")
        self.assertIsNotNone(dune["removed_at"])
        self.assertEqual(len(films["watchlist"]), 2)
        self.assertEqual(sum(w["removed_at"] is not None for w in films["watchlist"]), 1)

    def test_the_series(self):
        series = self.read_json(self.archive(), "series.json")
        (viewing,) = series["viewings"]
        self.assertEqual(viewing["level"], "episode")
        self.assertEqual(viewing["show"]["title"], "Twin Peaks")
        self.assertEqual((viewing["season"], viewing["episode"]), (1, 2))
        self.assertEqual(viewing["review"], "Owls.")
        self.assertEqual(len(series["watchlist"]), 1)
        self.assertTrue(TvProgress.objects.filter(user=self.user, derived=True).exists())
        self.assertEqual([s["state"] for s in series["standings"]], ["dropped"])

    def test_a_recap_comes_with_its_link_and_its_facts(self):
        Recap.objects.create(
            user=self.user,
            year=2020,
            key="kept-key-1",
            facts={"year": 2020, "films": []},
            made_at=timezone.now(),
            card=b"png",
        )
        (recap,) = self.read_json(self.archive(), "recaps.json")
        self.assertEqual((recap["year"], recap["counts"]), (2020, "public"))
        self.assertTrue(recap["link"].endswith("/recap/kept-key-1/"))
        self.assertNotIn("card", recap)

    def test_the_lists_owned_and_shared(self):
        lists = self.read_json(self.archive(), "lists.json")
        (mine,) = lists["owned"]
        self.assertEqual(mine["title"], "Heists")
        self.assertEqual([e["position"] for e in mine["entries"]], [1, 2])
        self.assertEqual(mine["entries"][0]["film"]["title"], "Heat")
        self.assertEqual(mine["entries"][0]["note"], "Best one")
        self.assertEqual(mine["entries"][1]["series"]["title"], "Twin Peaks")
        self.assertEqual(mine["shared_with"], [{"username": "grace", "role": "editor"}])
        self.assertEqual(
            [(s["title"], s["owner"], s["role"]) for s in lists["shared_with_me"]],
            [("Space", "grace", "viewer")],
        )

    def test_follows_blocks_and_mutes(self):
        social = self.read_json(self.archive(), "social.json")
        self.assertEqual(
            [f["remote_actor_id"] for f in social["following"]],
            ["https://remote.example/users/peer"],
        )
        self.assertEqual(social["following"][0]["state"], "accepted")
        self.assertEqual(
            [f["remote_actor_id"] for f in social["followers"]],
            ["https://remote.example/users/peer2"],
        )
        self.assertEqual(
            social["blocking"][0]["remote_actor_id"], "https://remote.example/users/peer3"
        )
        self.assertEqual(
            social["muting"][0]["remote_actor_id"], "https://remote.example/users/peer4"
        )

    def test_reactions_and_the_answers_they_wrote(self):
        things = self.read_json(self.archive(), "interactions.json")
        self.assertEqual(things["reactions"][0]["kind"], "Like")
        self.assertEqual(things["reactions"][0]["post"], "https://remote.example/notes/1")
        (answer,) = things["answers"]
        self.assertEqual(answer["content_html"], "<p>My answer</p>")

    def test_connections_and_imports_without_a_secret(self):
        data = self.read_json(self.archive(), "connections.json")
        (server,) = data["media_servers"]
        self.assertEqual(server["label"], "Living room")
        self.assertEqual(server["remote_user_name"], "ada-jf")
        self.assertIs(server["record_plays"], False)
        self.assertEqual(
            set(server),
            {
                "service",
                "label",
                "remote_user_name",
                "record_plays",
                "record_marks",
                "record_ratings",
                "record_favourites",
                "created_at",
            },
        )
        (job,) = data["imports"]
        self.assertEqual(
            (job["source"], job["total"], job["stats"]), ("letterboxd", 12, {"applied": 12})
        )

    def test_decisions_with_the_appeal_and_the_reports_filed(self):
        data = self.read_json(self.archive(), "moderation.json")
        (decision,) = data["decisions"]
        self.assertEqual(decision["kind"], "warn")
        self.assertEqual(decision["reason"], "Be kind")
        self.assertEqual(decision["rules"], [{"id": 1, "text": "No insults"}])
        self.assertEqual(decision["appeal"]["text"], "I was kind")
        self.assertEqual(decision["appeal"]["answer"], "Still no")
        self.assertEqual(data["reports_filed"][0]["category"], "spam")
        self.assertEqual(len(data["reports_filed"]), 1)

    def test_the_outbox_is_an_ordered_collection_of_their_own_live_notes(self):
        outbox = self.read_json(self.archive(), "outbox.json")
        self.assertEqual(outbox["type"], "OrderedCollection")
        self.assertEqual(outbox["id"], "https://localhost:8000/users/ada/outbox")
        items = outbox["orderedItems"]
        live = FediActivity.objects.filter(
            actor=self.actor, type__in=("Create", "Update"), deleted_at__isnull=True
        )
        self.assertGreater(live.count(), 2)
        self.assertEqual(outbox["totalItems"], live.count())
        self.assertEqual(len(items), live.count())
        words = {item["object"].get("content") for item in items}
        self.assertLessEqual({"words one", "words two"}, words)
        self.assertFalse({"words gone", "words withdrawn", "words somebody-elses"} & words)
        # Read as the outbox serves it: an edit says Create, with no edit mark.
        self.assertEqual({item["type"] for item in items}, {"Create"})
        edited = next(i for i in items if i["object"].get("content") == "words two")
        self.assertNotIn("updated", edited)
        self.assertNotIn("updated", edited["object"])

    def test_the_readme_says_what_each_file_holds_in_the_members_language(self):
        readme = self.archive().read("README.txt").decode()
        for name in ("films.json", "outbox.json", "letterboxd/", "series.json"):
            self.assertIn(name, readme)
        self.assertIn("ada", readme)
        self.assertIn("Series are not in Letterboxd's format", readme)
        UserProfile.objects.filter(user=self.user).update(language="fr")
        self.assertIn("ada", zipfile.ZipFile(self.build().path).read("README.txt").decode())


class LetterboxdFilesTests(ArchiveCase):
    def test_the_diary_has_a_row_per_viewing_and_flags_rewatches(self):
        rows = self.read_csv(self.archive(), "letterboxd/diary.csv")
        self.assertEqual(
            list(rows[0]),
            ["Date", "Name", "Year", "Letterboxd URI", "Rating", "Rewatch", "Tags", "Watched Date"],
        )
        heat = [r for r in rows if r["Name"] == "Heat"]
        self.assertEqual([r["Rewatch"] for r in heat], ["", "Yes"])
        self.assertEqual([r["Watched Date"] for r in heat], ["2024-03-01", "2024-03-10"])
        self.assertEqual([r["Rating"] for r in heat], ["3.5", "4.5"])
        self.assertEqual({r["Letterboxd URI"] for r in rows}, {""})
        self.assertEqual(heat[0]["Year"], "1995")
        self.assertNotIn("Dune", {r["Name"] for r in rows})

    def test_the_diary_keeps_each_day_where_it_was_given_wherever_the_member_is_now(self):
        UserProfile.objects.filter(user=self.user).update(time_zone="America/New_York")
        rows = self.read_csv(self.archive(), "letterboxd/diary.csv")
        self.assertEqual(
            [r["Watched Date"] for r in rows if r["Name"] == "Heat"], ["2024-03-01", "2024-03-10"]
        )

    def test_a_grade_off_the_half_star_scale_is_rounded_and_zero_is_no_grade(self):
        rows = self.read_csv(self.archive(), "letterboxd/diary.csv")
        self.assertEqual({r["Rating"] for r in rows if r["Name"] == "Heat"}, {"3.5", "4.5"})
        alien = next(r for r in rows if r["Name"].endswith("Alien"))
        self.assertEqual(alien["Rating"], "")

    def test_a_title_a_spreadsheet_would_run_is_made_inert(self):
        rows = self.read_csv(self.archive(), "letterboxd/watched.csv")
        self.assertIn("'=Alien", {r["Name"] for r in rows})

    def test_watched_has_one_row_per_film(self):
        rows = self.read_csv(self.archive(), "letterboxd/watched.csv")
        self.assertEqual(sorted(r["Name"] for r in rows), ["'=Alien", "Heat"])

    def test_ratings_hold_the_latest_grade_of_each_graded_film(self):
        rows = self.read_csv(self.archive(), "letterboxd/ratings.csv")
        self.assertEqual([(r["Name"], r["Rating"]) for r in rows], [("Heat", "4.5")])

    def test_reviews_hold_only_the_viewings_with_words(self):
        rows = self.read_csv(self.archive(), "letterboxd/reviews.csv")
        self.assertEqual(
            [(r["Name"], r["Review"], r["Rating"]) for r in rows],
            [("Heat", "Cold and great.", "3.5")],
        )

    def test_the_watchlist_leaves_out_what_was_taken_off(self):
        rows = self.read_csv(self.archive(), "letterboxd/watchlist.csv")
        self.assertEqual([r["Name"] for r in rows], ["Dune"])

    def read_back(self, archive):
        from imports.sources import letterboxd

        export = io.BytesIO()
        with zipfile.ZipFile(export, "w") as inner:
            for name in ("diary", "watched", "ratings", "reviews", "watchlist"):
                inner.writestr(f"{name}.csv", archive.read(f"letterboxd/{name}.csv"))
        export.seek(0)
        return letterboxd.read(export)

    def test_the_diary_reads_back_through_the_importer(self):
        entries = self.read_back(self.archive())
        heat = next(e for e in entries if e.title == "Heat")
        self.assertEqual((heat.rating, heat.review), (4.5, "Cold and great."))
        self.assertEqual(heat.year, 1995)
        self.assertEqual([str(day) for _ref, day in heat.viewings], ["2024-03-01", "2024-03-10"])

    def test_a_title_or_review_starting_with_a_dash_comes_back_as_it_left(self):
        film = Movie.objects.create(
            tmdb_id=4242,
            title="-1",
            overview="",
            tmdb_poster_path="",
            release_date=datetime(2013, 1, 1).date(),
        )
        logged(
            user=self.user,
            movie=film,
            watched_date=timezone.now(),
            rating=3.0,
            review="- the loop, then the twist",
        )
        archive = self.archive()

        rows = self.read_csv(archive, "letterboxd/reviews.csv")
        self.assertIn(
            ("-1", "- the loop, then the twist"), {(r["Name"], r["Review"]) for r in rows}
        )
        back = next(e for e in self.read_back(archive) if e.year == 2013)
        self.assertEqual((back.title, back.review), ("-1", "- the loop, then the twist"))


class NothingPrivateLeavesTests(ArchiveCase):
    def test_no_secret_is_anywhere_in_the_archive(self):
        archive = self.archive()
        everything = b"\n".join(archive.read(name) for name in archive.namelist())
        user = User.objects.get(pk=self.user.pk)
        for secret in (
            self.actor.private_key_pem.strip().splitlines()[1],
            user.password,
            self.hook_secret,
            PULL_TOKEN,
            "pull-secret",
            "BINDCODE",
            "jelly.internal",
            IP_ADDRESS,
            STAFF_NOTE,
            PUSH_ENDPOINT,
            PUSH_KEY,
            "BKCODELEAK123",
            MODERATOR,
            "Reported about ada",
        ):
            with self.subTest(secret=secret[:20]):
                self.assertNotIn(secret.encode(), everything)
        self.assertNotIn(TOTPDevice.objects.get(user=self.user).key.encode(), everything)

    def test_what_belongs_to_other_members_is_not_in_it(self):
        archive = self.archive()
        everything = b"\n".join(archive.read(name) for name in archive.namelist())
        self.assertNotIn(b"somebody-elses", everything)
        self.assertNotIn(b"Not mine", everything)


class AskingTests(ArchiveCase):
    def setUp(self):
        super().setUp()
        self.client.force_login(self.user)

    def test_the_page_offers_to_prepare_an_archive(self):
        page = self.client.get(reverse("data_export"))
        self.assertContains(page, "Prepare my archive")
        self.assertNotContains(page, "Download my archive")

    def test_the_account_tab_links_to_it(self):
        page = self.client.get(reverse("settings"))
        self.assertContains(page, reverse("data_export"))

    def test_asking_builds_the_archive_and_tells_the_member(self):
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(reverse("data_export"), follow=True)
        export = self.user.data_exports.get()
        self.assertIsNotNone(export.ready_at)
        self.assertTrue(export.path.is_file())
        self.assertEqual(export.size, export.path.stat().st_size)
        self.assertRegex(export.file_name, rf"^{self.user.pk}-[A-Za-z0-9_-]{{22}}\.zip$")
        self.assertContains(response, reverse("data_export_download", args=[export.pk]))
        told = Notification.objects.get(recipient=self.user, kind=Notification.EXPORT)
        self.assertEqual(told.subject_url, reverse("data_export"))
        self.assertEqual(told.ap_id, f"moviebuff:export:{export.pk}")

    def test_the_file_is_written_in_one_piece(self):
        with self.captureOnCommitCallbacks(execute=True):
            self.client.post(reverse("data_export"))
        self.assertEqual([p.suffix for p in self.dir.iterdir()], [".zip"])

    def test_one_a_day(self):
        self.client.post(reverse("data_export"))
        response = self.client.post(reverse("data_export"), follow=True)
        self.assertEqual(self.user.data_exports.count(), 1)
        self.assertContains(response, "already today")
        self.assertNotContains(response, "Prepare my archive")

    def test_again_after_the_day(self):
        self.client.post(reverse("data_export"))
        self.user.data_exports.update(
            created_at=timezone.now() - EXPORT_EVERY - timedelta(minutes=1)
        )
        self.client.post(reverse("data_export"))
        self.assertEqual(self.user.data_exports.count(), 2)

    def test_a_failed_build_does_not_use_up_the_day(self):
        from unittest.mock import patch

        with patch("moviebuff.export.write_archive", side_effect=OSError("disk full: ada's film")):
            with self.assertLogs("users.services_exports", "ERROR") as logged:
                self.client.post(reverse("data_export"))
        export = self.user.data_exports.get()
        self.assertIsNotNone(export.failed_at)
        self.assertIsNone(export.ready_at)
        self.assertEqual(list(self.dir.iterdir()), [])
        self.assertNotIn("ada's film", "\n".join(logged.output))
        self.assertFalse(Notification.objects.filter(kind=Notification.EXPORT).exists())
        page = self.client.get(reverse("data_export"))
        self.assertContains(page, "could not be made")
        self.assertContains(page, "Prepare my archive")

    def test_only_a_post_asks(self):
        self.client.get(reverse("data_export"))
        self.assertEqual(self.user.data_exports.count(), 0)
        self.assertEqual(self.client.put(reverse("data_export")).status_code, 405)

    def test_a_post_without_the_csrf_token_is_refused(self):
        from django.test import Client

        client = Client(enforce_csrf_checks=True)
        client.force_login(self.user)
        self.assertEqual(client.post(reverse("data_export")).status_code, 403)
        self.assertEqual(self.user.data_exports.count(), 0)

    def test_signed_out_goes_to_sign_in(self):
        self.client.logout()
        response = self.client.post(reverse("data_export"))
        self.assertEqual(response.status_code, 302)
        self.assertIn(reverse("login"), response["Location"])
        self.assertEqual(DataExport.objects.count(), 0)

    def test_a_queue_that_is_down_says_so_and_frees_the_day(self):
        from unittest.mock import patch

        with patch("users.views_export.build_data_export.delay", side_effect=ConnectionError):
            response = self.client.post(reverse("data_export"), follow=True)
        self.assertContains(response, "could not be started")
        self.assertIsNotNone(self.user.data_exports.get().failed_at)


class HeldBackMembersTests(ArchiveCase):
    def setUp(self):
        super().setUp()
        self.client.force_login(self.user)

    def test_a_suspended_member_reaches_it_from_their_standing_and_takes_the_archive(self):
        restrict(self.user, restriction=Restriction.SUSPENDED)

        self.assertContains(self.client.get(reverse("account_standing")), reverse("data_export"))
        self.assertContains(self.client.get(reverse("data_export")), "Prepare my archive")
        with self.captureOnCommitCallbacks(execute=True):
            self.client.post(reverse("data_export"))
        export = self.user.data_exports.get()
        response = self.client.get(reverse("data_export_download", args=[export.pk]))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(b"".join(response.streaming_content), export.path.read_bytes())

    def test_a_frozen_member_may_ask_for_one(self):
        restrict(self.user, restriction=Restriction.FROZEN)

        with self.captureOnCommitCallbacks(execute=True):
            self.client.post(reverse("data_export"))

        self.assertIsNotNone(self.user.data_exports.get().ready_at)


class DownloadTests(ArchiveCase):
    def setUp(self):
        super().setUp()
        self.export = self.build()
        self.url = reverse("data_export_download", args=[self.export.pk])

    def test_the_owner_gets_the_zip(self):
        self.client.force_login(self.user)
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "application/zip")
        self.assertEqual(response["Cache-Control"], "private, no-store")
        today = timezone.localtime(self.export.ready_at).date().isoformat()
        self.assertIn(f'filename="moviebuff-ada-{today}.zip"', response["Content-Disposition"])
        self.assertTrue(response["Content-Disposition"].startswith("attachment"))
        body = b"".join(response.streaming_content)
        self.assertEqual(body, self.export.path.read_bytes())
        self.assertIn("account.json", zipfile.ZipFile(io.BytesIO(body)).namelist())

    def test_another_member_gets_a_404(self):
        self.client.force_login(self.other)
        self.assertEqual(self.client.get(self.url).status_code, 404)

    def test_signed_out_goes_to_sign_in(self):
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 302)

    def test_an_expired_archive_is_a_404_even_before_it_is_swept(self):
        DataExport.objects.filter(pk=self.export.pk).update(
            ready_at=timezone.now() - EXPORT_KEPT_FOR - timedelta(minutes=1)
        )
        self.client.force_login(self.user)
        self.assertEqual(self.client.get(self.url).status_code, 404)

    def test_a_file_that_is_gone_is_a_404(self):
        self.export.path.unlink()
        self.client.force_login(self.user)
        self.assertEqual(self.client.get(self.url).status_code, 404)

    def test_an_archive_still_being_made_is_a_404(self):
        waiting = DataExport.objects.create(user=self.user)
        self.client.force_login(self.user)
        self.assertEqual(
            self.client.get(reverse("data_export_download", args=[waiting.pk])).status_code, 404
        )

    def test_a_file_name_that_climbs_out_of_the_directory_is_never_served(self):
        outside = self.dir.parent / f"outside-{self.user.pk}.zip"
        outside.write_bytes(b"not an archive")
        self.addCleanup(outside.unlink)
        DataExport.objects.filter(pk=self.export.pk).update(file_name=f"../{outside.name}")
        self.client.force_login(self.user)
        self.assertEqual(self.client.get(self.url).status_code, 404)

    def test_the_page_says_when_it_runs_out(self):
        self.client.force_login(self.user)
        page = self.client.get(reverse("data_export"))
        self.assertContains(page, "Download my archive")
        self.assertContains(page, self.url)


class ForgettingTests(ArchiveCase):
    def test_an_archive_is_deleted_with_its_row_after_its_days(self):
        old = self.build()
        fresh = self.build(self.other)
        DataExport.objects.filter(pk=old.pk).update(
            ready_at=timezone.now() - EXPORT_KEPT_FOR - timedelta(minutes=1)
        )
        with self.captureOnCommitCallbacks(execute=True):
            self.assertEqual(forget_old_exports(), 1)
        self.assertFalse(DataExport.objects.filter(pk=old.pk).exists())
        self.assertFalse(old.path.exists())
        self.assertTrue(fresh.path.is_file())

    def test_a_row_whose_file_is_missing_goes(self):
        export = self.build()
        export.path.unlink()
        self.assertEqual(drop_old_exports(), 1)
        self.assertFalse(DataExport.objects.filter(pk=export.pk).exists())

    def test_a_build_that_never_finished_goes_after_the_same_days(self):
        stuck = DataExport.objects.create(user=self.user)
        DataExport.objects.filter(pk=stuck.pk).update(
            created_at=timezone.now() - EXPORT_KEPT_FOR - timedelta(minutes=1)
        )
        self.assertEqual(drop_old_exports(), 1)

    def test_a_file_no_row_names_goes_once_it_is_a_day_old(self):
        kept = self.build()
        stray = self.dir / "1-stray.part"
        stray.write_bytes(b"left by a crash")
        recent = self.dir / "1-recent.part"
        recent.write_bytes(b"still being written")
        old = timezone.now().timestamp() - 2 * 86400
        os.utime(stray, (old, old))
        drop_old_exports()
        self.assertFalse(stray.exists())
        self.assertTrue(recent.exists())
        self.assertTrue(kept.path.is_file())


class ErasureTests(ArchiveCase):
    def test_erasing_the_account_deletes_its_archives(self):
        export = self.build()
        other = self.build(self.other)
        path = export.path
        self.assertTrue(path.is_file())
        user = User.objects.get(pk=self.user.pk)
        with self.captureOnCommitCallbacks(execute=True):
            erase_account(user)
        self.assertFalse(path.exists())
        self.assertFalse(DataExport.objects.filter(pk=export.pk).exists())
        self.assertTrue(other.path.is_file())

    def test_the_file_goes_only_once_the_deletion_has_committed(self):
        export = self.build()
        path = export.path
        with self.captureOnCommitCallbacks(execute=False) as callbacks:
            export.delete()
        self.assertTrue(path.is_file())
        for callback in callbacks:
            callback()
        self.assertFalse(path.exists())
