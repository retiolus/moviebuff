"""The year tab on a member's own page, and the watched shelf narrowed to a year."""

import datetime
import re
from unittest.mock import patch

from django.contrib.auth.models import User
from django.test import SimpleTestCase, TestCase
from django.urls import reverse
from django.utils import timezone

from fedi.audience import Visibility
from moviebuff.shelves import GRADE_STEPS, grade_step
from movies.models import Movie, Watched, Watchlist
from recap.models import Recap


def at(year, month=1, day=1):
    return timezone.make_aware(datetime.datetime(year, month, day, 20))


class YearTabTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user(username="alice", password="pw")
        User.objects.create_user(username="bob", password="pw")
        cls.year = timezone.localdate().year - 1
        cls.rewatched = Movie.objects.create(title="Rewatched", genres=["Drama"])
        cls.first = Movie.objects.create(title="First time", genres=["Animation"], runtime="90")
        cls.secret = Movie.objects.create(title="Kept to myself", genres=["Comedy"])
        Watched.objects.create(user=cls.user, movie=cls.rewatched, watched_date=at(cls.year - 3))
        Watched.objects.create(user=cls.user, movie=cls.rewatched, watched_date=at(cls.year, 5))
        Watched.objects.create(
            user=cls.user, movie=cls.first, watched_date=at(cls.year, 6, 2), rating=4.5
        )
        Watched.objects.create(
            user=cls.user,
            movie=cls.secret,
            watched_date=at(cls.year, 7),
            visibility=Visibility.DIRECT,
        )

    def _page(self, username="alice", **asked):
        return self.client.get(reverse("actor", args=[username]), {"tab": "year", **asked})

    def test_the_owner_reads_the_year_with_their_private_entries_counted(self):
        self.client.force_login(self.user)
        response = self._page(year=self.year)
        self.assertEqual(response.status_code, 200)
        drawn = response.context["year"]
        self.assertEqual(drawn["year"], self.year)
        self.assertEqual(drawn["totals"]["films"], 3)
        self.assertContains(response, "First time")
        self.assertContains(response, 'href="?tab=year"')

    def test_a_sparse_year_hides_what_it_has_nothing_for(self):
        quiet = User.objects.create_user(username="quiet", password="pw")
        film = Movie.objects.create(title="Only one", tmdb_vote_average=8.0)
        Watched.objects.create(
            user=quiet, movie=film, watched_date=at(self.year, 3), watched_precision="month"
        )
        self.client.force_login(quiet)
        response = self.client.get(
            reverse("actor", args=["quiet"]), {"tab": "year", "year": self.year}
        )
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, "Day by day")
        self.assertNotContains(response, "Your best rated")
        self.assertContains(response, "Best of the year")
        self.assertNotContains(response, "bi-chat-quote")
        self.assertEqual(response.context["year"]["tiles"], 1)

    def test_the_charts_keep_a_decimal_point_in_french(self):
        profile = self.user.userprofile
        profile.language = "fr"
        profile.save()
        self.client.force_login(self.user)
        response = self._page(year=self.year)
        self.assertContains(response, "Jour par jour")
        self.assertIsNone(re.search(r'(x|width|cx|x1|x2)="\d+,\d', response.content.decode()))

    def test_a_year_asked_of_the_shelf_and_holding_nothing_is_kept(self):
        self.client.force_login(self.user)
        response = self.client.get(
            reverse("actor", args=["alice"]), {"tab": "watched", "year": self.year - 1}
        )
        self.assertEqual(response.context["shelf"]["year"], self.year - 1)
        self.assertEqual(list(response.context["page_obj"].object_list), [])

    def test_the_year_under_way_asks_for_a_few_viewings_before_it_draws(self):
        starting = User.objects.create_user(username="newcomer", password="pw")
        today = timezone.localdate()
        for title in ("One", "Two"):
            Watched.objects.create(
                user=starting,
                movie=Movie.objects.create(title=title),
                watched_date=at(today.year, today.month, 1),
            )
        self.client.force_login(starting)
        response = self.client.get(reverse("actor", args=["newcomer"]), {"tab": "year"})
        self.assertTrue(response.context["year"]["starting"])
        self.assertEqual(response.context["year"]["missing"], 3)
        self.assertContains(response, "3 more viewings")
        self.assertNotContains(response, "Every movie of the year")
        self.assertContains(response, "/search/")

        Watchlist.objects.create(user=starting, movie=Movie.objects.create(title="Someday"))
        response = self.client.get(reverse("actor", args=["newcomer"]), {"tab": "year"})
        self.assertContains(response, 'href="?tab=watchlist"')

    def test_the_year_under_way_keeps_its_verdict_until_1_december(self):
        member = User.objects.create_user(username="patient", password="pw")
        today = timezone.localdate()
        for n in range(5):
            Watched.objects.create(
                user=member,
                movie=Movie.objects.create(title=f"Film {n}", genres=["Drama"]),
                watched_date=at(today.year, 1, 1),
                rating=4,
            )
        self.client.force_login(member)
        verdicts = ("year-podium", "year-ribbon", "year-grades")
        for month, held in ((11, True), (12, False)):
            with (
                self.subTest(month=month),
                patch(
                    "django.utils.timezone.localdate",
                    return_value=datetime.date(today.year, month, 20),
                ),
            ):
                response = self.client.get(reverse("actor", args=["patient"]), {"tab": "year"})
                self.assertContains(response, "Every movie of the year")
                self.assertEqual("arrives on 1 December" in response.content.decode(), held)
                for verdict in verdicts:
                    self.assertEqual(verdict in response.content.decode(), not held)

    def test_a_past_year_shows_whatever_little_it_holds(self):
        self.client.force_login(self.user)
        response = self._page(year=self.year - 3)
        self.assertFalse(response.context["year"]["starting"])
        self.assertContains(response, "Every movie of the year")
        # Too little for a recap: nothing offers to share one.
        share = reverse("recap_manage", args=[self.year - 3])
        self.assertNotContains(response, share)
        # A recap made of it stays within reach, to be taken back.
        recap = Recap.objects.create(
            user=self.user, year=self.year - 3, key="k", facts={}, made_at=timezone.now()
        )
        self.assertContains(self._page(year=self.year - 3), share)
        recap.delete()
        for n in range(4):
            Watched.objects.create(
                user=self.user,
                movie=Movie.objects.create(title=f"Back then {n}"),
                watched_date=at(self.year - 3, 2),
            )
        self.assertContains(self._page(year=self.year - 3), share)

    def test_anybody_else_is_sent_back_to_the_activity_tab(self):
        self.client.force_login(User.objects.get(username="bob"))
        response = self._page()
        self.assertIsNone(response.context["year"])
        self.assertNotContains(response, 'href="?tab=year"')

    def test_the_tab_opens_on_last_year_in_january_and_until_this_one_takes_shape(self):
        member = User.objects.create_user(username="importer", password="pw")
        today = timezone.localdate()
        for n in range(5):
            Watched.objects.create(
                user=member,
                movie=Movie.objects.create(title=f"Last {n}"),
                watched_date=at(today.year - 1, 3),
            )
        this_year = [Movie.objects.create(title=f"Now {n}") for n in range(5)]
        self.client.force_login(member)
        for seen, month, opened in (
            (2, 12, today.year - 1),
            (5, 12, today.year),
            (5, 1, today.year - 1),
        ):
            Watched.objects.filter(user=member, movie__in=this_year).delete()
            for movie in this_year[:seen]:
                Watched.objects.create(user=member, movie=movie, watched_date=at(today.year, 1, 1))
            with (
                self.subTest(seen=seen, month=month),
                patch(
                    "django.utils.timezone.localdate",
                    return_value=datetime.date(today.year, month, 20),
                ),
            ):
                page = self.client.get(reverse("actor", args=["importer"]), {"tab": "year"})
                self.assertEqual(page.context["year"]["year"], opened)

    def test_a_year_nobody_logged_in_falls_back_to_this_one(self):
        self.client.force_login(self.user)
        self.assertEqual(self._page(year="1901").context["year"]["year"], timezone.localdate().year)

    def test_the_watched_shelf_narrowed_to_a_year_keeps_what_was_first_seen_in_it(self):
        self.client.force_login(self.user)
        response = self.client.get(
            reverse("actor", args=["alice"]), {"tab": "watched", "year": self.year}
        )
        titles = {card["title"] for card in response.context["page_obj"].object_list}
        self.assertEqual(titles, {"Rewatched", "First time", "Kept to myself"})
        self.assertIn(self.year - 3, response.context["shelf"]["years"])

    def test_a_visitor_narrowing_by_year_sees_no_private_entry(self):
        response = self.client.get(
            reverse("actor", args=["alice"]), {"tab": "watched", "year": self.year}
        )
        titles = {card["title"] for card in response.context["page_obj"].object_list}
        self.assertEqual(titles, {"Rewatched", "First time"})

    def _shelf(self, **asked):
        response = self.client.get(reverse("actor", args=["alice"]), {"tab": "watched", **asked})
        return {card["title"] for card in response.context["page_obj"].object_list}, response

    def test_a_past_year_draws_its_grades_its_countries_and_its_extremes(self):
        self.client.force_login(self.user)
        response = self._page(year=self.year)
        self.assertContains(response, "year-grades")
        self.assertContains(response, f'href="?tab=watched&amp;year={self.year}&amp;grade=4.5"')

    def test_a_rewatch_is_found_in_its_year_by_the_title_s_one_grade(self):
        changed = Movie.objects.create(title="Seen again")
        Watched.objects.create(
            user=self.user, movie=changed, watched_date=at(self.year, 2), rating=3.0
        )
        Watched.objects.create(user=self.user, movie=changed, watched_date=at(self.year + 1, 2))
        self.client.force_login(self.user)
        self.assertIn("Seen again", self._shelf(year=self.year + 1, grade="3.0")[0])
        self.assertIn("Seen again", self._shelf(year=self.year, grade="3.0")[0])
        self.assertNotIn("Seen again", self._shelf(grade="5")[0])

    def test_every_step_of_grade_is_offered_and_no_other(self):
        self.client.force_login(self.user)
        titles, response = self._shelf(grade="1.0")
        self.assertEqual(response.context["shelf"]["grades"], GRADE_STEPS)
        self.assertEqual(titles, set())
        titles, response = self._shelf(grade="2.8")
        self.assertIsNone(response.context["shelf"]["grade"])
        self.assertIn("First time", titles)


class GradeStepTests(SimpleTestCase):
    def test_a_grade_between_two_steps_is_read_as_the_nearer(self):
        for given, step in ((3.6, 3.5), (3.9, 4.0), (3.75, 4.0), (3.0, 3.0), (0.2, 0.5)):
            with self.subTest(given=given):
                self.assertEqual(grade_step(given), step)
