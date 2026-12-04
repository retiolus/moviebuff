"""Tracking through the views."""

from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from tv.models import TvEpisode, TvProgress, TvSeason, TvShow, TvWatch, TvWatchlist
from tv.services.progress import set_progress
from tv.services.viewings import quick_watch
from tv.services.watchlist import set_watchlist


class ProgressActionTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user("member", password="pass-for-tests")
        cls.show = TvShow.objects.create(tmdb_id=1, title="Show")
        cls.season = TvSeason.objects.create(show=cls.show, season_number=1, episode_count=3)
        cls.episode = TvEpisode.objects.create(season=cls.season, episode_number=1)
        TvEpisode.objects.create(season=cls.season, episode_number=2)
        TvEpisode.objects.create(season=cls.season, episode_number=3)

    def setUp(self):
        self.client.force_login(self.user)

    def test_setting_a_progress_state_records_it(self):
        response = self.client.post(
            reverse("tv_set_progress", args=["show", self.show.id]), {"state": "watching"}
        )
        self.assertRedirects(response, self.show.get_absolute_url())
        self.assertEqual(TvProgress.objects.get(user=self.user, show=self.show).state, "watching")

    def test_changing_the_state_updates_the_one_row(self):
        # A member moving on holds one standing per subject: the second POST
        # rewrites the row rather than stacking a second one beside it.
        url = reverse("tv_set_progress", args=["show", self.show.id])
        self.client.post(url, {"state": "watching"})
        self.client.post(url, {"state": "dropped"})
        rows = TvProgress.objects.filter(user=self.user, show=self.show)
        self.assertEqual(rows.count(), 1)
        self.assertEqual(rows.get().state, "dropped")

    def test_watched_is_never_set_by_hand(self):
        url = reverse("tv_set_progress", args=["show", self.show.id])
        self.client.post(url, {"state": "watched"})
        self.assertFalse(TvProgress.objects.filter(user=self.user, show=self.show).exists())

    def test_recording_progress_leaves_the_watchlist_entry_standing(self):
        set_watchlist(self.user, self.show)
        self.client.post(
            reverse("tv_set_progress", args=["show", self.show.id]), {"state": "watching"}
        )
        self.assertTrue(TvWatchlist.objects.filter(user=self.user, show=self.show).exists())
        self.assertEqual(TvProgress.objects.get(user=self.user, show=self.show).state, "watching")

    def test_a_count_never_lowers_a_standing_the_member_declared(self):
        set_progress(self.user, self.show, TvProgress.WATCHED)
        quick_watch(self.user, self.episode)
        show_row = TvProgress.objects.get(user=self.user, show=self.show)
        self.assertEqual(show_row.state, "watched")
        self.assertFalse(show_row.derived)

    def test_the_season_a_ticked_episode_belongs_to_is_counted(self):
        set_progress(self.user, self.show, TvProgress.WATCHED)
        quick_watch(self.user, self.episode)
        season_row = TvProgress.objects.get(user=self.user, season=self.episode.season)
        self.assertEqual(season_row.state, "watching")
        self.assertTrue(season_row.derived)

    def test_clearing_a_progress_state(self):
        set_progress(self.user, self.show, TvProgress.WATCHING)
        self.client.post(reverse("tv_clear_progress", args=["show", self.show.id]))
        self.assertFalse(TvProgress.objects.filter(user=self.user, show=self.show).exists())

    def test_clearing_leaves_behind_what_the_ticked_episodes_still_say(self):
        quick_watch(self.user, self.episode)
        set_progress(self.user, self.show, TvProgress.DROPPED)
        self.client.post(reverse("tv_clear_progress", args=["show", self.show.id]))
        row = TvProgress.objects.get(user=self.user, show=self.show)
        self.assertEqual(row.state, TvProgress.WATCHING)
        # Counted, not declared: nothing was published, and the next tick may move it.
        self.assertTrue(row.derived)

    def test_an_unknown_state_and_the_watchlist_word_are_refused(self):
        for state in ("bogus", "watchlist"):
            with self.subTest(state=state):
                self.client.post(
                    reverse("tv_set_progress", args=["show", self.show.id]), {"state": state}
                )
                self.assertFalse(TvProgress.objects.filter(user=self.user, show=self.show).exists())

    def test_a_progress_action_requires_a_login(self):
        self.client.logout()
        url = reverse("tv_set_progress", args=["show", self.show.id])
        self.client.post(url, {"state": "watching"})
        self.assertFalse(TvProgress.objects.filter(show=self.show).exists())

    def test_an_episode_holds_no_progress_of_its_own(self):
        for name in ("tv_set_progress", "tv_clear_progress"):
            response = self.client.post(
                reverse(name, args=["episode", self.episode.id]), {"state": "watching"}
            )
            self.assertEqual(response.status_code, 404)
        with self.assertRaises(TypeError):
            set_progress(self.user, self.episode, TvProgress.WATCHED)


class WatchlistActionTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user("member", password="pass-for-tests")
        cls.show = TvShow.objects.create(tmdb_id=1, title="Show")
        cls.season = TvSeason.objects.create(show=cls.show, season_number=1)
        cls.episode = TvEpisode.objects.create(season=cls.season, episode_number=1)

    def setUp(self):
        self.client.force_login(self.user)

    def test_adding_to_the_watchlist_records_the_intention(self):
        # The route carries no field at all: an intention has no state to pick.
        response = self.client.post(reverse("tv_watchlist_add", args=["show", self.show.id]))
        self.assertRedirects(response, self.show.get_absolute_url())
        self.assertTrue(TvWatchlist.objects.filter(user=self.user, show=self.show).exists())

    def test_adding_twice_keeps_the_one_row(self):
        url = reverse("tv_watchlist_add", args=["show", self.show.id])
        self.client.post(url)
        self.client.post(url)
        self.assertEqual(TvWatchlist.objects.filter(user=self.user, show=self.show).count(), 1)

    def test_a_season_is_set_aside_on_its_own(self):
        response = self.client.post(reverse("tv_watchlist_add", args=["season", self.season.id]))
        self.assertRedirects(response, self.season.get_absolute_url())
        self.assertTrue(TvWatchlist.objects.filter(user=self.user, season=self.season).exists())
        self.assertFalse(TvWatchlist.objects.filter(user=self.user, show=self.show).exists())

    def test_a_series_and_one_of_its_seasons_are_never_both_listed(self):
        for listed, pressed in (("show", "season"), ("season", "show")):
            with self.subTest(listed=listed):
                subjects = {"show": self.show, "season": self.season}
                entry = set_watchlist(self.user, subjects[listed])

                self.client.post(reverse("tv_watchlist_add", args=[pressed, subjects[pressed].id]))

                self.assertEqual(list(TvWatchlist.objects.filter(user=self.user)), [entry])
                entry.delete()

    def test_each_page_lights_the_watchlist_from_the_other_level(self):
        second = TvSeason.objects.create(show=self.show, season_number=2)
        remove = reverse("tv_watchlist_remove", args=["show", self.show.id])
        for listed, named in (([self.season], "Season 1"), ([self.season, second], "Seasons 1, 2")):
            with self.subTest(named=named):
                for season in listed:
                    set_watchlist(self.user, season)

                show_page = self.client.get(self.show.get_absolute_url()).content.decode()
                response = self.client.post(remove)

                self.assertIn(f'action="{remove}"', show_page)
                self.assertIn(f'<span class="state-badge-label">{named}</span>', show_page)
                self.assertIn(f'title="Take {named} off your watchlist"', show_page)
                self.assertRedirects(response, self.show.get_absolute_url())
                self.assertFalse(TvWatchlist.objects.live().filter(user=self.user).exists())

        set_watchlist(self.user, self.show)
        season_page = self.client.get(self.season.get_absolute_url()).content.decode()

        through = f'href="{self.show.get_absolute_url()}" title="The whole series is on your'
        self.assertIn(through, season_page)
        self.assertIn('<span class="state-badge-label">Whole series</span>', season_page)
        self.assertNotIn(reverse("tv_watchlist_add", args=["season", self.season.id]), season_page)

    def test_removing_takes_it_back_off_the_watchlist(self):
        set_watchlist(self.user, self.show)
        self.client.post(reverse("tv_watchlist_remove", args=["show", self.show.id]))
        self.assertFalse(TvWatchlist.objects.filter(user=self.user, show=self.show).exists())

    def test_removing_from_the_watchlist_leaves_the_progress_alone(self):
        # The other direction of the same independence: dropping the intention
        # says nothing about how far the member actually got.
        set_watchlist(self.user, self.show)
        set_progress(self.user, self.show, TvProgress.WATCHING)
        self.client.post(reverse("tv_watchlist_remove", args=["show", self.show.id]))
        self.assertEqual(TvProgress.objects.get(user=self.user, show=self.show).state, "watching")

    def test_a_watchlist_action_requires_a_login(self):
        self.client.logout()
        self.client.post(reverse("tv_watchlist_add", args=["show", self.show.id]))
        self.assertFalse(TvWatchlist.objects.filter(show=self.show).exists())

    def test_an_episode_is_never_set_aside(self):
        # One sets a series or a season aside, never a single S3E7 — the rule the
        # missing episode column states, refused at the route and at the service.
        for name in ("tv_watchlist_add", "tv_watchlist_remove"):
            response = self.client.post(reverse(name, args=["episode", self.episode.id]))
            self.assertEqual(response.status_code, 404)
        with self.assertRaises(TypeError):
            set_watchlist(self.user, self.episode)


class LogActionTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user("member", password="pass-for-tests")
        cls.show = TvShow.objects.create(tmdb_id=1, title="Show")
        cls.season = TvSeason.objects.create(show=cls.show, season_number=1)
        cls.episode = TvEpisode.objects.create(season=cls.season, episode_number=1)

    def setUp(self):
        self.client.force_login(self.user)

    def test_the_log_form_page_renders(self):
        response = self.client.get(reverse("tv_log", args=["episode", self.episode.id]))
        self.assertEqual(response.status_code, 200)

    def test_logging_an_episode_records_one_viewing(self):
        response = self.client.post(
            reverse("tv_log", args=["episode", self.episode.id]),
            {"watched_date": "2026-08-01", "rating": "4.5", "review": "Great"},
        )
        self.assertRedirects(response, self.episode.get_absolute_url())
        watch = TvWatch.objects.get(user=self.user, episode=self.episode)
        self.assertEqual(watch.rating, 4.5)
        self.assertEqual(watch.review, "Great")

    def test_relogging_updates_in_place_rather_than_stacking(self):
        url = reverse("tv_log", args=["episode", self.episode.id])
        self.client.post(url, {"watched_date": "2026-08-01", "rating": "4.5"})
        self.client.post(url, {"watched_date": "2026-08-02", "rating": "3.0"})
        watches = TvWatch.objects.filter(user=self.user, episode=self.episode)
        self.assertEqual(watches.count(), 1)
        self.assertEqual(watches.get().rating, 3.0)

    def test_a_quick_watch_marks_today_and_does_not_double(self):
        url = reverse("tv_quick_watch", args=["episode", self.episode.id])
        self.assertRedirects(self.client.post(url), self.episode.get_absolute_url())
        self.client.post(url)
        self.assertEqual(TvWatch.objects.filter(user=self.user, episode=self.episode).count(), 1)

    def test_a_tick_from_the_season_list_goes_back_to_its_row(self):
        season_row = f"{self.episode.season.get_absolute_url()}#episode-{self.episode.id}"
        tick = reverse("tv_quick_watch", args=["episode", self.episode.id])
        self.assertRedirects(
            self.client.post(tick, {"from": "season"}), season_row, fetch_redirect_response=False
        )
        untick = reverse("tv_unmark_watched", args=["episode", self.episode.id])
        self.assertRedirects(
            self.client.post(untick, {"from": "season"}), season_row, fetch_redirect_response=False
        )
        self.assertFalse(TvWatch.objects.filter(user=self.user, episode=self.episode).exists())

    def test_the_season_list_offers_ticks_that_stay_on_it(self):
        body = self.client.get(self.episode.season.get_absolute_url()).content.decode()
        row = body.split(f'id="episode-{self.episode.id}"', 1)[1].split("</li>", 1)[0]
        self.assertIn('name="from" value="season"', row)
        self.assertIn('hx-target="#tv-season-live"', row)
        self.assertIn('hx-select-oob="#ratings"', row)
        self.assertIn('id="ratings"', body)
        self.assertIn('id="tv-season-live"', body)

    def test_editing_a_viewing(self):
        watch = TvWatch.objects.create(
            user=self.user, episode=self.episode, watched_date=timezone.now(), rating=2.0
        )
        self.client.post(
            reverse("tv_edit_watch", args=[watch.id]),
            {"watched_date": "2026-08-03", "rating": "5.0"},
        )
        watch.refresh_from_db()
        self.assertEqual(watch.rating, 5.0)

    def test_deleting_a_viewing(self):
        watch = TvWatch.objects.create(
            user=self.user, episode=self.episode, watched_date=timezone.now()
        )
        response = self.client.post(reverse("tv_delete_watch", args=[watch.id]))
        self.assertRedirects(response, self.episode.get_absolute_url())
        self.assertFalse(TvWatch.objects.filter(id=watch.id).exists())

    def test_a_member_cannot_touch_another_members_viewing(self):
        other = User.objects.create_user("other", password="pass-for-tests")
        watch = TvWatch.objects.create(
            user=other, episode=self.episode, watched_date=timezone.now()
        )
        self.assertEqual(
            self.client.post(reverse("tv_delete_watch", args=[watch.id])).status_code, 404
        )
        self.assertTrue(TvWatch.objects.filter(id=watch.id).exists())
