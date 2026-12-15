"""The page a guest lands on: the fan of best rated titles, the services, the latest grades."""

from datetime import timedelta

from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import transaction
from django.db.models import F
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from fedi.audience import Visibility
from fedi.models import FediActivity
from moviebuff.landing import (
    FAN_POOL,
    LATELY,
    highest_rated,
    rated_by_members,
    rated_pool,
    services,
)
from moviebuff.viewing_dates import Precision
from movies.entries import log_viewing as log_film_viewing
from movies.models import Movie, Watched
from notifications.tests.harness import a_member
from tv.models import TvEpisode, TvSeason, TvShow, TvWatch
from tv.services.entries import log_viewing as log_tv_viewing
from users.models import Restriction

NOW = timezone.now()


def graded_when_written():
    for model in (Watched, TvWatch):
        model.objects.filter(rating__isnull=False).update(graded_at=F("created_at"))


def first(pool, count):
    return pool[:count]


def a_film(number: int, **fields) -> Movie:
    fields.setdefault("tmdb_poster_path", f"/{number}.jpg")
    return Movie.objects.create(title=f"Film {number}", overview="", tmdb_id=number, **fields)


def a_show(number: int, **fields) -> TvShow:
    fields.setdefault("tmdb_poster_path", f"/s{number}.jpg")
    return TvShow.objects.create(title=f"Show {number}", tmdb_id=number, **fields)


class HighestRatedTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.alice, cls.bob = a_member("alice"), a_member("bob")
        cls.films = [a_film(number) for number in range(1, 7)]
        for film, rating in zip(cls.films, (5.0, 4.5, 4.0, 3.5, 3.0, 2.5), strict=True):
            for member in (cls.alice, cls.bob):
                Watched.objects.create(watched_date=NOW, user=member, movie=film, rating=rating)

    def fanned(self):
        return [rated.title for rated in highest_rated(rated_pool(), first)]

    def test_the_best_goes_in_front_and_the_others_fan_out_from_it(self):
        one, two, three, four, five, _six = self.films

        self.assertEqual(self.fanned(), [four, two, one, three, five])
        self.assertEqual(highest_rated(rated_pool(), first)[2].average, 5.0)
        self.assertEqual(highest_rated(rated_pool(), first)[2].members, 2)

    def test_the_five_are_drawn_from_the_best_rated_only(self):
        for number in range(7, 13):
            film = a_film(number)
            for member in (self.alice, self.bob):
                Watched.objects.create(watched_date=NOW, user=member, movie=film, rating=1.0)
        drawn_from = []

        highest_rated(rated_pool(), lambda pool, count: drawn_from.extend(pool) or pool[:count])

        self.assertEqual(len(drawn_from), FAN_POOL)
        self.assertTrue(set(self.films) <= {rated.title for rated in drawn_from})

    def test_a_member_counts_once_at_their_latest_grade(self):
        six = self.films[5]
        Watched.objects.create(watched_date=NOW, user=self.alice, movie=six, rating=5.0)

        rated = next(rated for rated in highest_rated(rated_pool(), first) if rated.title == six)

        self.assertEqual((rated.average, rated.members), (3.75, 2))

    def test_fewer_than_five_titles_rated_by_two_members_draw_no_fan(self):
        Watched.objects.filter(user=self.bob, movie__in=self.films[3:]).delete()

        self.assertEqual(highest_rated(rated_pool(), first), [])

    def test_what_keeps_a_title_off_the_fan(self):
        best = self.films[0]
        profile = self.bob.userprofile
        for reason, change in (
            ("a grade kept to followers", lambda: self.bobs_grade().update(visibility="followers")),
            ("a grade taken back", lambda: self.bobs_grade().update(removed_at=timezone.now())),
            ("a member held back", lambda: self.set(profile, restriction=Restriction.LIMITED)),
            ("a member not to be found", lambda: self.set(profile, fedi_discoverable=False)),
            ("a member gone", lambda: self.set(self.bob, is_active=False)),
            ("sexual content", lambda: self.set(best, sensitive_categories=["ecchi"])),
            ("no poster", lambda: self.set(best, tmdb_poster_path="")),
        ):
            with self.subTest(reason), transaction.atomic():
                change()
                self.assertNotIn(best, self.fanned())
                transaction.set_rollback(True)

    def test_a_series_is_ranked_on_the_grades_of_the_whole_series(self):
        whole, by_season = a_show(1), a_show(2)
        season = TvSeason.objects.create(show=by_season, season_number=1)
        for member in (self.alice, self.bob):
            TvWatch.objects.create(watched_date=NOW, user=member, show=whole, rating=5.0)
            TvWatch.objects.create(watched_date=NOW, user=member, season=season, rating=5.0)

        fanned = self.fanned()

        self.assertIn(whole, fanned)
        self.assertNotIn(by_season, fanned)

    def bobs_grade(self):
        return Watched.objects.filter(user=self.bob, movie=self.films[0])

    @staticmethod
    def set(row, **fields):
        type(row).objects.filter(pk=row.pk).update(**fields)


@override_settings(ACTIVITYPUB_ENABLED=True, ACTIVITYPUB_DOMAIN="https://example.com")
class RatedByMembersTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        names = ("ann", "ben", "cat", "dan")
        cls.ann, cls.ben, cls.cat, cls.dan = (a_member(name) for name in names)
        cls.film, cls.again = a_film(1), a_film(2)
        cls.show = a_show(3)
        cls.season = TvSeason.objects.create(show=cls.show, season_number=2)
        cls.episode = TvEpisode.objects.create(season=cls.season, episode_number=5)
        # Two members graded earlier, below the four newest until one of those goes.
        earlier_film = a_film(4)
        for name in ("eve", "fay"):
            Watched.objects.create(
                watched_date=NOW, user=a_member(name), movie=earlier_film, rating=2.0
            )
        Watched.objects.update(created_at=NOW - timedelta(days=10))
        before = NOW - timedelta(days=400)
        cls.first_time = Watched.objects.create(
            user=cls.ann, movie=cls.again, rating=3.0, watched_date=before
        )
        cls.rewatch = Watched.objects.create(
            user=cls.ann, movie=cls.again, rating=4.0, watched_date=NOW
        )
        cls.reviewed = Watched.objects.create(
            watched_date=NOW, user=cls.ben, movie=cls.film, rating=4.5, review="A glorious mess."
        )
        TvWatch.objects.create(watched_date=NOW, user=cls.cat, season=cls.season, rating=5.0)
        TvWatch.objects.create(watched_date=NOW, user=cls.dan, episode=cls.episode, rating=3.5)
        graded_when_written()

    def test_the_newest_with_words_is_set_apart_and_one_row_each_for_the_others(self):
        featured, rows = rated_by_members()

        self.assertEqual((featured.member, featured.review), (self.ben, "A glorious mess."))
        self.assertEqual([row.member for row in rows], [self.dan, self.cat, self.ann])

    def test_each_row_says_what_was_graded(self):
        _featured, rows = rated_by_members()
        said = [(row.title, str(row.verb), str(row.part)) for row in rows]

        self.assertEqual(
            said,
            [
                (self.show, "watched", "S02E05"),
                (self.show, "finished", "Season 2"),
                (self.again, "rewatched", ""),
            ],
        )

    def test_a_viewing_kept_from_strangers_does_not_make_a_rewatch(self):
        Watched.objects.filter(pk=self.first_time.pk).update(visibility=Visibility.DIRECT)

        _featured, rows = rated_by_members()

        self.assertEqual(str(rows[-1].verb), "watched")

    def test_what_keeps_a_grade_out(self):
        for reason, change in (
            ("a spoiler", lambda: self.ben_s().update(spoiler=True)),
            ("kept to followers", lambda: self.ben_s().update(visibility=Visibility.FOLLOWERS)),
            ("graded long ago", lambda: self.ben_s().update(graded_at=self.long_ago())),
            (
                "sexual content",
                lambda: Movie.objects.filter(pk=self.film.pk).update(
                    sensitive_categories=["ecchi"]
                ),
            ),
            ("imported", lambda: self.ben_s().update(activity=self.a_backfilled_note())),
            (
                "a member held back",
                lambda: (
                    type(self.ben.userprofile)
                    .objects.filter(user=self.ben)
                    .update(restriction=Restriction.FROZEN)
                ),
            ),
        ):
            with self.subTest(reason), transaction.atomic():
                change()
                self.assertNotIn(self.ben, self.members_shown())
                transaction.set_rollback(True)

    def test_a_series_marked_as_sexual_content_is_kept_out_at_every_level(self):
        TvShow.objects.filter(pk=self.show.pk).update(sensitive_categories=["ecchi"])

        self.assertNotIn(self.show, [entry.title for entry in self.shown()])
        self.assertEqual(len(self.shown()), 4)

    def test_a_series_without_a_poster_leaves_the_member_their_previous_grade(self):
        bare = a_show(9, tmdb_poster_path="")
        TvWatch.objects.create(
            watched_date=NOW, user=self.dan, show=bare, rating=1.0, graded_at=timezone.now()
        )

        dans = [entry.title for entry in self.shown() if entry.member == self.dan]

        self.assertEqual(dans, [self.show])

    def test_a_grade_given_today_on_a_viewing_logged_long_ago_is_shown_as_today_s(self):
        long_ago = timezone.now() - timedelta(days=365)
        for grade in (self.grade_a_film, self.grade_a_series):
            with self.subTest(grade.__name__), transaction.atomic():
                member = a_member("gil")
                given = timezone.now()
                title = grade(member, long_ago)

                shown = {entry.member: entry for entry in self.shown()}

                self.assertEqual(shown[member].title, title)
                self.assertGreaterEqual(shown[member].written, given)
                transaction.set_rollback(True)

    def test_fewer_than_four_members_draw_nothing(self):
        Watched.objects.filter(user__username__in=["eve", "fay", "ann"]).delete()

        self.assertIsNone(rated_by_members())

    def test_without_a_review_the_newest_is_set_apart(self):
        Watched.objects.filter(pk=self.reviewed.pk).update(review="")

        featured, _rows = rated_by_members()

        self.assertEqual(featured.member, self.dan)

    @staticmethod
    def grade_a_film(member, long_ago):
        film = a_film(5)
        viewing = Watched.objects.create(
            user=member, movie=film, watched_date=long_ago, visibility=Visibility.PUBLIC
        )
        Watched.objects.filter(pk=viewing.pk).update(created_at=long_ago)
        viewing.refresh_from_db()
        log_film_viewing(
            member,
            viewing,
            watched_date=long_ago,
            watched_precision=Precision.DAY,
            rating=4.0,
            review="Better than I remembered.",
            spoiler=False,
            visibility=Visibility.PUBLIC,
        )
        return film

    @staticmethod
    def grade_a_series(member, long_ago):
        show = a_show(6)
        viewing = TvWatch.objects.create(
            user=member, show=show, watched_date=long_ago, visibility=Visibility.PUBLIC
        )
        TvWatch.objects.filter(pk=viewing.pk).update(created_at=long_ago)
        viewing.refresh_from_db()
        viewing.rating, viewing.review = 4.0, "Better than I remembered."
        log_tv_viewing(member, viewing, was=(long_ago, Precision.DAY))
        return show

    def shown(self):
        rated = rated_by_members()
        return [rated[0], *rated[1]] if rated else []

    def members_shown(self):
        return [entry.member for entry in self.shown()]

    def ben_s(self):
        return Watched.objects.filter(pk=self.reviewed.pk)

    def a_backfilled_note(self):
        return FediActivity.objects.create(
            actor=self.ben.fediactor,
            ap_id="https://example.com/activities/imported",
            type="Create",
            payload={"type": "Create", "object": {"type": "Note"}},
            backfilled=True,
        )

    @staticmethod
    def long_ago():
        return timezone.now() - LATELY - timedelta(days=1)


class ServicesTests(SimpleTestCase):
    def test_each_service_says_how_it_works_with_moviebuff(self):
        self.assertEqual(
            [(service.name, str(service.line)) for service in services()],
            [
                ("Letterboxd", "Import"),
                ("Trakt", "Import"),
                ("MyAnimeList", "Import"),
                ("Jellyfin", "Import, live"),
                ("Plex", "Import, live"),
            ],
        )


@override_settings(ACTIVITYPUB_ENABLED=True, ACTIVITYPUB_DOMAIN="https://example.com")
class LandingPageTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        members = [a_member(f"member{number}") for number in range(4)]
        for number in range(1, 6):
            film = a_film(number)
            for member in members[:2]:
                Watched.objects.create(
                    watched_date=NOW, user=member, movie=film, rating=4.0, review="Fine."
                )
        for number, member in enumerate(members[2:], start=6):
            Watched.objects.create(watched_date=NOW, user=member, movie=a_film(number), rating=3.0)
        show = a_show(8)
        for member in members[2:]:
            TvWatch.objects.create(watched_date=NOW, user=member, show=show, rating=4.5)
        graded_when_written()

    def test_a_guest_sees_the_fan_the_services_and_the_latest_grades(self):
        # However much the server holds; one of them asks whether visitors may see a recap.
        with self.assertNumQueries(8):
            self.client.get(reverse("home"))
        # A link shared on the Fediverse brings hundreds of guests within a minute.
        with self.assertNumQueries(1):
            response = self.client.get(reverse("home"))

        self.assertTemplateUsed(response, "moviebuff/landing.html")
        self.assertContains(response, "Highest rated by members")
        self.assertContains(response, 'class="landing-card ', count=5)
        self.assertContains(response, "Rated by members")
        self.assertContains(response, '<li class="landing-entry', count=4)
        self.assertContains(response, reverse("actor", args=["member0"]))
        self.assertContains(response, "Import, live", count=2)

    def test_an_empty_server_shows_what_it_is_and_nothing_thin(self):
        Watched.objects.all().delete()

        response = self.client.get(reverse("home"))

        self.assertNotContains(response, "Highest rated by members")
        self.assertNotContains(response, "Rated by members")
        self.assertContains(response, "Works with")
        self.assertContains(response, "Fediverse")

    def test_the_landing_page_makes_no_development_claim_by_default(self):
        self.assertNotContains(self.client.get(reverse("home")), "development only")

    @override_settings(DEV_SERVER_NOTICE=True)
    def test_a_development_server_warns_its_guests(self):
        self.assertContains(self.client.get(reverse("home")), "development only")


class SignedInTests(TestCase):
    """A member is never shown the pitch: "/" opens on the feed."""

    @classmethod
    def setUpTestData(cls):
        cls.bob = get_user_model().objects.create_user(username="bob", password="hunter2hunter2")

    def test_a_signed_in_member_goes_to_the_feed(self):
        # "/" is the installed app's start_url.
        self.client.force_login(self.bob)
        self.assertRedirects(self.client.get(reverse("home")), reverse("subscribed_timeline"))

    def test_the_page_the_bar_leads_to_is_not_the_one_the_brand_leads_to(self):
        self.client.force_login(self.bob)
        landed_on = self.client.get(reverse("home"), follow=True).redirect_chain[-1][0]
        self.assertNotEqual(landed_on, reverse("actor", args=["bob"]))

    def test_signing_in_lands_where_opening_the_app_lands(self):
        # A first sign-in goes to the welcome page instead.
        type(self.bob).objects.filter(pk=self.bob.pk).update(last_login=timezone.now())
        signed_in = self.client.post(
            reverse("login"), {"username": "bob", "password": "hunter2hunter2"}
        )
        self.assertRedirects(signed_in, settings.LOGIN_REDIRECT_URL)
        self.assertEqual(settings.LOGIN_REDIRECT_URL, reverse("subscribed_timeline"))
