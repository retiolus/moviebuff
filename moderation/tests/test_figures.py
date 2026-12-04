"""The figures tab: each figure counted in its period and in the one before."""

from datetime import timedelta
from unittest.mock import patch

from django.core.cache import cache
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from fedi.models import (
    FediActivity,
    FediLike,
    FediReaction,
    FediRemoteActivity,
    FediRemoteActor,
    FediReport,
    FediServer,
    FediShare,
)
from lists.models import List
from moderation.models import AccountDecision, Appeal, Capability, DecisionKind
from moderation.selectors_figures import DEFAULT_PERIOD, Figure, figures_for, period_of
from movies.models import Movie, Watched
from tv.models import TvEpisode, TvSeason, TvShow, TvWatch
from users.models import SignUpRequest

from .harness import a_member, a_role, a_superuser, staff


def days_ago(n: float):
    return timezone.now() - timedelta(days=n)


def the_page(client, **query):
    return client.get(reverse("moderation_figures"), query)


class FiguresTestCase(TestCase):
    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)


class WhoMayReadFiguresTests(FiguresTestCase):
    def test_a_guest_and_a_member_without_a_role_are_told_nothing_is_there(self):
        self.assertEqual(the_page(self.client).status_code, 404)
        self.client.force_login(a_member("alice"))
        self.assertEqual(the_page(self.client).status_code, 404)

    def test_staff_without_the_capability_are_refused(self):
        self.client.force_login(staff("ops", a_role("Ops", 5, Capability.VIEW_DEVOPS)))
        self.assertEqual(the_page(self.client).status_code, 403)

    def test_the_capability_opens_it_under_monitoring_beside_the_waiting_queues(self):
        self.client.force_login(staff("mod", a_role("Mods", 5, Capability.VIEW_DASHBOARD)))
        page = the_page(self.client)

        self.assertEqual(page.status_code, 200)
        groups = {
            group["key"]: [tab["key"] for tab in group["tabs"]]
            for group in page.context["sections"]
        }
        self.assertEqual(groups, {"queues": ["home"], "monitoring": ["figures"]})


class PeriodTests(FiguresTestCase):
    def test_only_the_offered_periods_are_taken(self):
        self.assertEqual(
            [period_of(raw) for raw in ("7", "30", "90", "12", "", "abc", "-7")],
            [7, 30, 90, DEFAULT_PERIOD, DEFAULT_PERIOD, DEFAULT_PERIOD, DEFAULT_PERIOD],
        )

    def test_the_page_follows_the_period_chosen(self):
        self.client.force_login(a_superuser())
        a_member("old").__class__.objects.filter(username="old").update(date_joined=days_ago(20))
        a_member("new")

        week = the_page(self.client, days=7).context["rows"][0][1]
        month = the_page(self.client, days=30).context["rows"][0][1]

        self.assertEqual(week, Figure(current=2, previous=0))
        self.assertEqual(month, Figure(current=3, previous=0))
        self.assertEqual(the_page(self.client).context["days"], 30)
        self.assertEqual(the_page(self.client, days=5).context["days"], 30)


class CountTests(FiguresTestCase):
    """Each figure holds what falls in the last 30 days and in the 30 before."""

    @classmethod
    def setUpTestData(cls):
        cls.alice = a_member("alice")
        cls.actor = cls.alice.fediactor
        cls.movie = Movie.objects.create(title="A film", tmdb_id=1)
        cls.show = TvShow.objects.create(tmdb_id=1, title="A series")
        cls.season = TvSeason.objects.create(show=cls.show, season_number=1, episode_count=4)

    def figures(self, days=30):
        cache.clear()
        return figures_for(days)

    def in_both_periods(self, make):
        """Make one row 10 days old, two 40 days old and one 100 days old."""
        for age in (10, 40, 40, 100):
            make(days_ago(age))

    def test_new_members_and_members_who_signed_in(self):
        users = type(self.alice).objects
        users.filter(pk=self.alice.pk).update(date_joined=days_ago(10), last_login=days_ago(3))
        old = a_member("old")
        users.filter(pk=old.pk).update(date_joined=days_ago(45), last_login=days_ago(40))

        figures = self.figures()

        self.assertEqual(figures["new_members"], Figure(1, 1))
        self.assertEqual(figures["active_members"], Figure(1, 1))

    def test_sign_up_requests(self):
        def make(when):
            made = SignUpRequest.objects.create(
                username=f"asked{when.timestamp()}", email="a@example.com", password="x"
            )
            SignUpRequest.objects.filter(pk=made.pk).update(created_at=when)

        self.in_both_periods(make)

        self.assertEqual(self.figures()["sign_up_requests"], Figure(1, 2))

    def test_entries_count_films_and_series_and_leave_out_rows_without_a_date(self):
        def make(when):
            made = Watched.objects.create(user=self.alice, movie=self.movie, watched_date=when)
            Watched.all_viewings.filter(pk=made.pk).update(created_at=when)

        self.in_both_periods(make)
        undated = Watched.objects.create(
            user=self.alice, movie=self.movie, watched_date=days_ago(2)
        )
        Watched.all_viewings.filter(pk=undated.pk).update(created_at=None)

        self.assertEqual(self.figures()["entries"], Figure(1, 2))

    def test_a_viewing_taken_back_still_counts_as_logged(self):
        made = Watched.objects.create(user=self.alice, movie=self.movie, watched_date=days_ago(2))
        Watched.all_viewings.filter(pk=made.pk).update(removed_at=timezone.now())

        self.assertEqual(self.figures()["entries"], Figure(1, 0))

    def test_entries_leave_out_what_an_import_or_a_media_server_brought(self):
        for source in ("letterboxd", "jellyfin"):
            made = Watched.objects.create(
                user=self.alice, movie=self.movie, watched_date=days_ago(2), source=source
            )
            Watched.all_viewings.filter(pk=made.pk).update(created_at=days_ago(2))
        TvWatch.objects.create(
            user=self.alice, show=self.show, watched_date=days_ago(2), source="jellyfin"
        )

        self.assertEqual(self.figures()["entries"], Figure(0, 0))

    def test_marking_a_season_counts_once_not_once_per_episode(self):
        mark = TvWatch.objects.create(user=self.alice, season=self.season, watched_date=days_ago(2))
        for number in (1, 2, 3):
            episode = TvEpisode.objects.create(season=self.season, episode_number=number)
            TvWatch.objects.create(
                user=self.alice, episode=episode, watched_date=days_ago(2), swept_by=mark
            )
        alone = TvEpisode.objects.create(season=self.season, episode_number=4)
        TvWatch.objects.create(user=self.alice, episode=alone, watched_date=days_ago(2))

        self.assertEqual(self.figures()["entries"], Figure(2, 0))

    def test_lists(self):
        def make(when):
            made = List.objects.create(owner=self.alice, title="A list")
            List.objects.filter(pk=made.pk).update(created_at=when)

        self.in_both_periods(make)

        self.assertEqual(self.figures()["lists"], Figure(1, 2))

    def test_posts_sent_are_creates_of_a_note_and_not_backfilled_ones(self):
        def make(when):
            made = FediActivity.objects.create(
                actor=self.actor,
                ap_id=f"https://example.com/a/{when.timestamp()}",
                type="Create",
                payload={"type": "Create", "object": {"type": "Note"}},
            )
            FediActivity.objects.filter(pk=made.pk).update(created_at=when)

        self.in_both_periods(make)
        FediActivity.objects.create(
            actor=self.actor,
            ap_id="https://example.com/a/like",
            type="Like",
            payload={"type": "Like", "object": {"type": "Note"}},
        )
        FediActivity.objects.create(
            actor=self.actor,
            ap_id="https://example.com/a/old",
            type="Create",
            payload={"type": "Create", "object": {"type": "Note"}},
            backfilled=True,
        )

        self.assertEqual(self.figures()["posts_sent"], Figure(1, 2))

    def test_posts_received_are_counted_by_the_day_they_were_published(self):
        remote = FediRemoteActor.objects.create(
            id="https://peer.example/users/bob", username="bob", host="peer.example"
        )

        def make(when):
            made = FediRemoteActivity.objects.create(
                remote_actor=remote,
                ap_id=f"https://peer.example/a/{when.timestamp()}",
                type="Create",
                payload={},
            )
            FediRemoteActivity.objects.filter(pk=made.pk).update(published_at=when)

        self.in_both_periods(make)

        self.assertEqual(self.figures()["posts_received"], Figure(1, 2))

    def test_reactions_given_and_received(self):
        def given(when):
            made = FediReaction.objects.create(
                actor=self.actor,
                kind=FediReaction.LIKE,
                object_id=f"https://peer.example/n/{when.timestamp()}",
                ap_id=f"https://example.com/r/{when.timestamp()}",
            )
            FediReaction.objects.filter(pk=made.pk).update(created_at=when)

        def received(when):
            for model in (FediLike, FediShare):
                made = model.objects.create(
                    parent_note_id="https://example.com/n/1",
                    ap_id=f"https://peer.example/{model.__name__}/{when.timestamp()}",
                    actor_id="https://peer.example/users/bob",
                )
                model.objects.filter(pk=made.pk).update(created_at=when)

        self.in_both_periods(given)
        self.in_both_periods(received)

        figures = self.figures()

        self.assertEqual(figures["reactions_given"], Figure(1, 2))
        self.assertEqual(figures["reactions_received"], Figure(2, 4))

    def test_reports_opened_and_closed_are_counted_each_by_its_own_date(self):
        opened_before = FediReport.objects.create(
            account="https://peer.example/users/a", ap_id="https://example.com/f/1"
        )
        FediReport.objects.filter(pk=opened_before.pk).update(
            created_at=days_ago(40), resolved_at=days_ago(5)
        )
        FediReport.objects.create(
            account="https://peer.example/users/b", ap_id="https://example.com/f/2"
        )

        figures = self.figures()

        self.assertEqual(figures["reports_opened"], Figure(1, 1))
        self.assertEqual(figures["reports_closed"], Figure(1, 0))

    def test_decisions_by_kind_and_appeals(self):
        for kind, age in (
            (DecisionKind.WARN, 3),
            (DecisionKind.WARN, 4),
            (DecisionKind.WARN, 50),
            (DecisionKind.FREEZE, 5),
        ):
            made = AccountDecision.objects.create(
                member=self.alice, username="alice", kind=kind, reason="why"
            )
            AccountDecision.objects.filter(pk=made.pk).update(created_at=days_ago(age))
        appealed = AccountDecision.objects.filter(kind=DecisionKind.FREEZE).first()
        made = Appeal.objects.create(decision=appealed, text="no")
        Appeal.objects.filter(pk=made.pk).update(created_at=days_ago(2))

        figures = self.figures()

        decisions = dict(figures["decisions"])
        self.assertEqual(decisions[DecisionKind.WARN], Figure(2, 1))
        self.assertEqual(decisions[DecisionKind.FREEZE], Figure(1, 0))
        self.assertEqual(decisions[DecisionKind.SUSPEND], Figure(0, 0))
        self.assertEqual(figures["appeals"], Figure(1, 0))

    def test_servers_and_remote_accounts_met(self):
        FediServer.objects.create(host="new.example", first_seen_at=days_ago(2))
        FediServer.objects.create(host="older.example", first_seen_at=days_ago(35))
        made = FediRemoteActor.objects.create(
            id="https://new.example/users/x", username="x", host="new.example"
        )
        FediRemoteActor.objects.filter(pk=made.pk).update(created_at=days_ago(1))

        figures = self.figures()

        self.assertEqual(figures["servers"], Figure(1, 1))
        self.assertEqual(figures["remote_accounts"], Figure(1, 0))

    def test_a_period_is_not_counted_into_the_one_after_it(self):
        FediServer.objects.create(
            host="edge.example", first_seen_at=days_ago(30) + timedelta(minutes=5)
        )

        self.assertEqual(self.figures(30)["servers"], Figure(1, 0))
        self.assertEqual(self.figures(7)["servers"], Figure(0, 0))
        self.assertEqual(self.figures(90)["servers"], Figure(1, 0))


class PageTests(FiguresTestCase):
    def test_the_difference_is_said_in_a_sign_and_in_words(self):
        self.assertEqual(Figure(5, 2).difference, 3)
        self.client.force_login(a_superuser())
        FediServer.objects.create(host="a.example", first_seen_at=days_ago(1))
        FediServer.objects.create(host="b.example", first_seen_at=days_ago(2))
        FediServer.objects.create(host="c.example", first_seen_at=days_ago(40))
        FediServer.objects.create(host="d.example", first_seen_at=days_ago(41))
        FediServer.objects.create(host="e.example", first_seen_at=days_ago(42))

        page = the_page(self.client)

        self.assertContains(page, "down")
        self.assertContains(page, "&minus;1")

    def test_the_figures_are_kept_for_ten_minutes(self):
        self.client.force_login(a_superuser())
        the_page(self.client)
        FediServer.objects.create(host="late.example")

        self.assertEqual(the_page(self.client).context["rows"][12][1].current, 0)

    # Outside the recap's window, whose banner reads more.
    @patch("recap.context_processors.banner", lambda user, today: None)
    def test_the_page_costs_a_bounded_number_of_queries(self):
        self.client.force_login(a_superuser())
        the_page(self.client)
        cache.clear()
        with CaptureQueriesContext(connection) as fresh:
            the_page(self.client)
        with CaptureQueriesContext(connection) as kept:
            the_page(self.client)

        self.assertLessEqual(len(fresh), 33)
        self.assertLessEqual(len(kept), 13)
