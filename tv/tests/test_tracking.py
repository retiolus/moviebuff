"""Shelving and logging through the views: manual shelves, one log per subject."""

from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from tv.models import TvEpisode, TvSeason, TvShelf, TvShow, TvWatch
from tv.services import quick_watch, set_shelf


class ShelfActionTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user("member", password="pass-for-tests")
        self.client.force_login(self.user)
        self.show = TvShow.objects.create(tmdb_id=1, title="Show")
        self.season = TvSeason.objects.create(show=self.show, season_number=1)
        self.episode = TvEpisode.objects.create(season=self.season, episode_number=1)

    def test_setting_a_shelf_records_the_state(self):
        response = self.client.post(
            reverse("tv_set_shelf", args=["show", self.show.id]), {"state": "watching"}
        )
        self.assertRedirects(response, self.show.get_absolute_url())
        self.assertEqual(TvShelf.objects.get(user=self.user, show=self.show).state, "watching")

    def test_changing_the_state_updates_the_one_row(self):
        set_shelf(self.user, self.show, "watchlist")
        self.client.post(reverse("tv_set_shelf", args=["show", self.show.id]), {"state": "watched"})
        rows = TvShelf.objects.filter(user=self.user, show=self.show)
        self.assertEqual(rows.count(), 1)
        self.assertEqual(rows.get().state, "watched")

    def test_logging_a_viewing_never_moves_a_hand_set_shelf(self):
        set_shelf(self.user, self.show, "watched")
        quick_watch(self.user, self.episode)
        self.assertEqual(TvShelf.objects.get(user=self.user, show=self.show).state, "watched")
        self.assertFalse(TvShelf.objects.filter(user=self.user, episode=self.episode).exists())

    def test_clearing_a_shelf(self):
        set_shelf(self.user, self.show, "watching")
        self.client.post(reverse("tv_clear_shelf", args=["show", self.show.id]))
        self.assertFalse(TvShelf.objects.filter(user=self.user, show=self.show).exists())

    def test_an_unknown_state_is_refused(self):
        self.client.post(reverse("tv_set_shelf", args=["show", self.show.id]), {"state": "bogus"})
        self.assertFalse(TvShelf.objects.filter(user=self.user, show=self.show).exists())

    def test_a_shelf_action_requires_a_login(self):
        self.client.logout()
        url = reverse("tv_set_shelf", args=["show", self.show.id])
        self.client.post(url, {"state": "watching"})
        self.assertFalse(TvShelf.objects.filter(show=self.show).exists())


class LogActionTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user("member", password="pass-for-tests")
        self.client.force_login(self.user)
        self.show = TvShow.objects.create(tmdb_id=1, title="Show")
        self.season = TvSeason.objects.create(show=self.show, season_number=1)
        self.episode = TvEpisode.objects.create(season=self.season, episode_number=1)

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
