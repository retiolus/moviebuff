"""The time zone a member's days are counted in, and whose day another member's entry shows."""

import datetime
from unittest import mock

from django.conf import settings
from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from fedi.models import FediActivity
from moviebuff.shelves import watched_cards, what_the_reader_made_of
from moviebuff.time_zones import COOKIE_NAME
from moviebuff.viewing_dates import Precision, start_of
from moviebuff.viewings import NOTHING_CHANGED
from moviebuff.year_review import titles_seen_in
from movies.models import Watched
from movies.tests.factories import corrected, logged
from movies.tests.test_logging import complete_movie
from tv.models import TvEpisode, TvSeason, TvShow, TvWatch
from tv.selectors import episodes_to_catch_up
from tv.services.viewings import set_watched
from users.models import UserProfile

# Already 2 December in Paris and Tokyo, still 1 December in New York.
LATE_EVENING = datetime.datetime(2026, 12, 1, 23, 30, tzinfo=datetime.UTC)
PARIS = "Europe/Paris"
NEW_YORK = "America/New_York"
TOKYO = "Asia/Tokyo"


class MemberZoneTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.movie = complete_movie()
        cls.user = User.objects.create_user("viewer", password="pass-for-tests")
        UserProfile.objects.filter(user=cls.user).update(country="FR", language="en")

    def setUp(self):
        self.client.force_login(self.user)

    def offered_day(self):
        with mock.patch("django.utils.timezone.now", return_value=LATE_EVENING):
            page = self.client.get(reverse("add_to_watched", args=[self.movie.id]))
        if 'value="02/12/2026"' in page.content.decode():
            return 2
        self.assertContains(page, 'value="01/12/2026"')
        return 1

    def stored(self):
        return UserProfile.objects.values_list("time_zone", "browser_time_zone").get(user=self.user)

    def test_today_is_the_chosen_zone_s_else_the_browser_s_else_the_server_s(self):
        cases = (
            # chosen, browser cookie, day offered, stored afterwards
            ("", "", 2, ("", "")),
            ("", NEW_YORK, 1, ("", NEW_YORK)),
            ("", "Factory", 1, ("", NEW_YORK)),
            (TOKYO, "America/Los_Angeles", 2, (TOKYO, "America/Los_Angeles")),
            ("", NEW_YORK, 1, ("", NEW_YORK)),
        )
        for chosen, browser, day, after in cases:
            with self.subTest(chosen=chosen, browser=browser):
                UserProfile.objects.filter(user=self.user).update(time_zone=chosen)
                self.client.cookies[COOKIE_NAME] = browser
                self.assertEqual(self.offered_day(), day)
                self.assertEqual(self.stored(), after)
                # Nothing of the member's zone is left for whatever runs next on the thread.
                self.assertEqual(timezone.get_current_timezone_name(), settings.TIME_ZONE)

    def test_settings_keep_a_zone_offered_there_and_say_which_the_browser_follows(self):
        UserProfile.objects.filter(user=self.user).update(browser_time_zone=NEW_YORK)
        page = self.client.get(reverse("settings"), {"tab": "account"})
        self.assertContains(page, f"Follow my browser ({NEW_YORK})")
        self.assertContains(page, f'<option value="{TOKYO}">Tokyo</option>', html=True)

        for posted, kept in ((TOKYO, TOKYO), ("US/Eastern", TOKYO), ("Nowhere", TOKYO), ("", "")):
            with self.subTest(posted=posted):
                self.client.post(
                    reverse("settings"),
                    {
                        "tab": "account",
                        "display_name": "",
                        "summary": "",
                        "website": "",
                        "time_zone": posted,
                    },
                )
                self.assertEqual(self.stored()[0], kept)


class DatedWhereItWasTests(TestCase):
    """A viewing keeps the day it was given where it was given, whoever reads it and wherever."""

    @classmethod
    def setUpTestData(cls):
        cls.movie = complete_movie()
        cls.author = User.objects.create_user("author", password="pass-for-tests")
        cls.reader = User.objects.create_user("reader", password="pass-for-tests")
        UserProfile.objects.filter(user=cls.author).update(time_zone=TOKYO)
        UserProfile.objects.filter(user=cls.reader).update(time_zone=NEW_YORK)

    def log_in_tokyo(self):
        with timezone.override(TOKYO):
            year = logged(
                user=self.author,
                movie=self.movie,
                watched_date=start_of(datetime.date(2015, 1, 1), Precision.YEAR),
                watched_precision=Precision.YEAR,
                review="Seen in 2015.",
            )
            day = logged(
                user=self.author,
                movie=self.movie,
                watched_date=start_of(datetime.date(2026, 11, 5), Precision.DAY),
                review="Seen on the fifth.",
            )
        return year, day

    def test_a_reader_elsewhere_sees_the_day_and_year_the_author_gave(self):
        self.log_in_tokyo()
        self.client.force_login(self.reader)

        page = self.client.get(reverse("movie_details", args=[self.movie.id]))

        self.assertContains(page, 'datetime="2015"')
        self.assertContains(page, 'datetime="2026-11-05"')
        with timezone.override(NEW_YORK):
            (card,) = watched_cards(self.author)
        self.assertEqual(card["years"], {2015, 2026})

    def test_a_trip_moves_no_day_and_saving_it_unchanged_keeps_it(self):
        year, day = self.log_in_tokyo()
        UserProfile.objects.filter(user=self.author).update(time_zone=NEW_YORK)
        self.client.force_login(self.author)

        box = self.client.get(reverse("edit_watched", args=[year.id]))
        self.client.post(
            reverse("edit_watched", args=[year.id]),
            {"watched_date": "2015", "review": "Seen in 2015.", "visibility": year.visibility},
        )

        self.assertContains(box, 'value="2015"')
        year.refresh_from_db()
        self.assertEqual((year.watched_day.year, year.watched_zone), (2015, TOKYO))
        page = self.client.get(reverse("movie_details", args=[self.movie.id]))
        self.assertContains(page, 'datetime="2026-11-05"')
        with timezone.override(NEW_YORK):
            self.assertEqual(titles_seen_in(self.author, 2015), 1)
            seen, _graded = what_the_reader_made_of(self.author, [self.movie.id], [])
        self.assertEqual(seen, {("movie", self.movie.id): datetime.date(2026, 11, 5)})
        # Logged again on the day it already holds: the same day, so nothing more is written.
        again = self.client.post(
            reverse("watch_again", args=[self.movie.id]),
            {"watched_date": "11/05/2026"},
            follow=True,
        )
        self.assertContains(again, NOTHING_CHANGED)
        self.assertEqual(Watched.objects.filter(user=self.author).count(), 2)
        # Logged on a day New York has not reached yet: saved again as it stands, never "to come".
        with (
            timezone.override(TOKYO),
            mock.patch("django.utils.timezone.now", return_value=LATE_EVENING),
        ):
            ahead = logged(user=self.author, movie=self.movie, watched_date=timezone.now())
        with mock.patch("django.utils.timezone.now", return_value=LATE_EVENING):
            saved = self.client.post(
                reverse("edit_watched", args=[ahead.id]),
                {"watched_date": "12/02/2026", "visibility": ahead.visibility},
            )
        self.assertEqual(saved.status_code, 302)

    def test_a_series_marked_in_tokyo_keeps_its_day_for_catch_up_and_ticks(self):
        show = TvShow.objects.create(tmdb_id=1, title="Weekly")
        season = TvSeason.objects.create(show=show, season_number=1, episode_count=3)
        aired = (datetime.date(2026, 11, 4), datetime.date(2026, 11, 5), datetime.date(2026, 11, 6))
        ticked, same_day, later = (
            TvEpisode.objects.create(season=season, episode_number=number, air_date=day)
            for number, day in enumerate(aired, start=1)
        )
        with timezone.override(TOKYO):
            marked = set_watched(
                self.author, season, watched_date=start_of(aired[1], Precision.DAY)
            )
        a_week_on = datetime.datetime(2026, 11, 10, 12, tzinfo=datetime.UTC)
        with (
            timezone.override(NEW_YORK),
            mock.patch("django.utils.timezone.now", return_value=a_week_on),
        ):
            # What aired on the day it was marked is not new, wherever it is read.
            self.assertEqual(episodes_to_catch_up(self.author, season), [later])
            # Picked with the date it holds: the episode takes that day too.
            set_watched(
                self.author,
                season,
                episodes_watched=[ticked],
                watched_date=marked.watched_date,
                watched_zone=marked.watched_zone,
            )
        tick = TvWatch.objects.get(user=self.author, episode=ticked)
        self.assertEqual(tick.watched_day, aired[1])

    def test_a_note_rewritten_away_from_its_author_says_the_day_it_was_given(self):
        _year, day = self.log_in_tokyo()
        # A moderator's rewrite, a merge or a worker: somebody else's zone.
        with timezone.override(NEW_YORK):
            corrected(day, rating=4.0)

        note = FediActivity.objects.get(pk=day.activity_id).payload["object"]
        self.assertEqual(note["startTime"], "2026-11-05T00:00:00+09:00")
        self.assertIn("2026-11-05", note["content"])
