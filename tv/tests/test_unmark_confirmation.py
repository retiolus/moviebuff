"""Taking a series entry back follows one rule, from every place that offers it."""

from datetime import timedelta

from django.contrib.auth import get_user_model
from django.contrib.messages import get_messages
from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from fedi.models import FediActivity
from moviebuff.shelf_rows import CORRECTION_WINDOW
from tv.models import TvEpisode, TvProgress, TvSeason, TvShow, TvWatch, TvWatchlist
from tv.services.entries import catch_up
from tv.services.progress import set_progress
from tv.services.removals import old_post_under
from tv.services.viewings import quick_watch, set_watched
from tv.services.watchlist import set_watchlist

LONG_AGO = timezone.now() - CORRECTION_WINDOW - timedelta(days=1)


def posted_long_ago(row, note="https://example.com/notes/1"):
    """Give ``row`` a post of its own, published more than an hour ago."""
    columns = ("created_at", "updated_at", "added_date")
    type(row)._base_manager.filter(pk=row.pk).update(
        ap_object_id=note, **{column: LONG_AGO for column in columns if hasattr(row, column)}
    )
    if row.activity_id:
        FediActivity.objects.filter(pk=row.activity_id).update(created_at=LONG_AGO)
    row.refresh_from_db()
    return row


class OneRuleTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user("alice", password="pwd")
        cls.show = TvShow.objects.create(tmdb_id=1, title="The Leftovers")
        cls.season = TvSeason.objects.create(show=cls.show, season_number=1, episode_count=2)
        cls.episode = TvEpisode.objects.create(season=cls.season, episode_number=1)
        cls.other = TvEpisode.objects.create(season=cls.season, episode_number=2)
        cls.url = reverse("tv_unmark_watched", args=["episode", cls.episode.id])
        cls.season_url = reverse("tv_unmark_watched", args=["season", cls.season.id])

    def setUp(self):
        self.client.force_login(self.user)

    def said(self, response):
        return [str(message) for message in get_messages(response.wsgi_request)]

    def ticked(self, episode=None):
        return TvWatch.objects.filter(user=self.user, episode=episode or self.episode)

    def test_a_bare_tick_comes_off_in_one_press(self):
        quick_watch(self.user, self.episode)

        response = self.client.post(self.url)

        self.assertFalse(self.ticked().exists())
        self.assertEqual(self.said(response), ["Taken off."])

    def test_a_review_of_the_last_hour_comes_off_in_one_press(self):
        quick_watch(self.user, self.episode)
        self.ticked().update(review="the finest hour of television ever made")

        self.client.post(self.url)

        self.assertFalse(TvWatch.all_viewings.filter(user=self.user, episode=self.episode))

    def test_nothing_to_ask_means_no_page_to_show(self):
        quick_watch(self.user, self.episode)

        self.assertEqual(self.client.get(self.url).status_code, 404)

    def test_an_old_post_is_asked_about_on_the_one_page(self):
        set_watched(self.user, self.episode)
        posted_long_ago(self.ticked().get())

        response = self.client.get(self.url)

        self.assertTemplateUsed(response, "moviebuff/retract_confirm.html")
        self.assertContains(response, "Posted on")
        self.assertContains(response, "Take it off, keep the post")

    def test_a_press_with_no_answer_is_sent_to_the_page_and_does_nothing(self):
        set_watched(self.user, self.episode)
        posted_long_ago(self.ticked().get())

        response = self.client.post(self.url)

        self.assertRedirects(response, self.url, status_code=303, target_status_code=200)
        self.assertTrue(self.ticked().exists())

    def test_a_script_pressing_it_is_told_to_open_the_page(self):
        set_watched(self.user, self.episode)
        posted_long_ago(self.ticked().get())

        response = self.client.post(self.url, headers={"HX-Request": "true"})

        self.assertEqual(response["HX-Redirect"], self.url)
        self.assertTrue(self.ticked().exists())

    def test_a_press_from_the_season_list_returns_there_after_the_page(self):
        set_watched(self.user, self.episode)
        posted_long_ago(self.ticked().get())

        asked = self.client.post(self.url, {"from": "season"})
        page = self.client.get(asked["Location"])
        answered = self.client.post(self.url, {"from": "season", "keep": "1"})

        self.assertContains(page, 'name="from" value="season"')
        self.assertTrue(answered["Location"].startswith(self.season.get_absolute_url()))

    def test_an_answer_sent_twice_lands_back_on_the_title(self):
        set_watched(self.user, self.episode)
        watch = posted_long_ago(self.ticked().get())
        url = reverse("tv_delete_watch", args=[watch.id])
        self.client.post(url, {"keep": "1"})

        again = self.client.post(url, {"keep": "1"})

        self.assertEqual(again.status_code, 302)

    def test_an_old_review_s_delete_opens_the_page(self):
        set_watched(self.user, self.episode, review="Mine.")
        watch = posted_long_ago(self.ticked().get())

        response = self.client.get(self.episode.get_absolute_url())

        url = reverse("tv_delete_watch", args=[watch.id])
        self.assertNotContains(response, f'action="{url}" data-confirm')

    def test_keeping_the_post_takes_the_entry_off_and_says_so(self):
        set_watched(self.user, self.episode)
        watch = posted_long_ago(self.ticked().get())

        response = self.client.post(self.url, {"keep": "1"})

        self.assertFalse(self.ticked().exists())
        self.assertTrue(TvWatch.all_viewings.filter(pk=watch.pk, removed_at__isnull=False))
        self.assertEqual(
            self.said(response), ["Taken off. Your post stays where it was published."]
        )

    def test_deleting_the_post_destroys_the_entry(self):
        set_watched(self.user, self.episode)
        watch = posted_long_ago(self.ticked().get())

        response = self.client.post(self.url, {"forget": "1"})

        self.assertFalse(TvWatch.all_viewings.filter(pk=watch.pk).exists())
        self.assertEqual(self.said(response), ["Taken off, and the post deleted."])

    def test_a_season_takes_every_episode_ticked_under_it_graded_or_not(self):
        set_watched(self.user, self.season, episodes_watched=[self.episode, self.other])
        self.ticked().update(rating=4.5, review="Mine.")
        set_progress(self.user, self.season, TvProgress.WATCHED)

        self.client.post(self.season_url)

        self.assertFalse(TvWatch.objects.filter(user=self.user, episode__season=self.season))
        self.assertFalse(TvWatch.objects.filter(user=self.user, season=self.season))
        self.assertFalse(TvProgress.objects.live().filter(user=self.user, season=self.season))

    def test_a_season_asks_once_about_an_old_post_under_it(self):
        set_watched(self.user, self.season, episodes_watched=[self.episode, self.other])
        posted_long_ago(self.ticked().get())

        response = self.client.post(self.season_url)

        self.assertRedirects(response, self.season_url, status_code=303, target_status_code=200)

    def test_one_answer_goes_for_every_post_of_a_season(self):
        set_watched(self.user, self.season, episodes_watched=[self.episode, self.other])
        kept = [
            posted_long_ago(self.ticked().get(), "https://example.com/notes/1"),
            posted_long_ago(
                TvWatch.objects.get(user=self.user, season=self.season),
                "https://example.com/notes/2",
            ),
        ]

        self.client.post(self.season_url, {"keep": "1"})

        for watch in kept:
            self.assertTrue(TvWatch.all_viewings.filter(pk=watch.pk, removed_at__isnull=False))

    def test_a_series_takes_its_seasons_viewings_and_standings_with_it(self):
        set_watched(self.user, self.season, episodes_watched=[self.episode, self.other])
        set_progress(self.user, self.season, TvProgress.WATCHED)
        set_progress(self.user, self.show, TvProgress.WATCHING)

        self.client.post(reverse("tv_unmark_watched", args=["show", self.show.id]))

        self.assertFalse(TvWatch.objects.filter(user=self.user).exists())
        self.assertFalse(TvProgress.objects.live().filter(user=self.user, derived=False))

    @override_settings(ACTIVITYPUB_ENABLED=True, ACTIVITYPUB_DOMAIN="https://example.com")
    def test_the_episode_page_offers_it_by_the_same_rule(self):
        quick_watch(self.user, self.episode)
        fresh = self.ticked().get()
        page = self.client.get(self.episode.get_absolute_url())
        with self.captureOnCommitCallbacks(execute=True):
            self.client.post(self.url)

        set_watched(self.user, self.episode)
        posted_long_ago(self.ticked().get())
        old = self.client.get(self.episode.get_absolute_url())

        self.assertContains(page, f'<form method="post" action="{self.url}">')
        self.assertFalse(TvWatch.all_viewings.filter(pk=fresh.pk).exists())
        self.assertTrue(FediActivity.objects.filter(type="Delete").exists())
        self.assertContains(old, f'href="{self.url}"')
        self.assertNotContains(old, f'action="{self.url}"')
        self.assertEqual(self.client.get(self.url).status_code, 200)

    def test_the_episode_page_offers_no_removal_of_another_member_s_viewing(self):
        bob = get_user_model().objects.create_user("bob", password="pwd")
        quick_watch(bob, self.episode)

        self.assertNotContains(self.client.get(self.episode.get_absolute_url()), self.url)

    def test_an_old_viewing_in_the_history_is_asked_about(self):
        set_watched(self.user, self.episode)
        watch = posted_long_ago(self.ticked().get())
        url = reverse("tv_delete_watch", args=[watch.id])

        self.assertContains(self.client.get(self.episode.get_absolute_url()), f'href="{url}"')
        response = self.client.post(url)

        self.assertRedirects(response, url, status_code=303, target_status_code=200)
        self.assertTrue(self.ticked().exists())

    def test_an_old_watchlist_line_is_asked_about(self):
        entry = posted_long_ago(set_watchlist(self.user, self.season))

        response = self.client.post(reverse("tv_watchlist_remove", args=["season", self.season.id]))

        page = reverse("tv_retract", args=["watchlist", "season", self.season.id])
        self.assertRedirects(response, page, status_code=303, target_status_code=200)
        self.client.post(page, {"forget": "1"})
        self.assertFalse(TvWatchlist.objects.filter(pk=entry.pk).exists())

    def test_an_old_standing_is_asked_about(self):
        set_progress(self.user, self.season, TvProgress.DROPPED)
        posted_long_ago(TvProgress.objects.get(user=self.user, season=self.season))

        response = self.client.post(reverse("tv_clear_progress", args=["season", self.season.id]))

        page = reverse("tv_retract", args=["progress", "season", self.season.id])
        self.assertRedirects(response, page, status_code=303, target_status_code=200)
        self.assertTrue(TvProgress.objects.live().filter(user=self.user, season=self.season))


@override_settings(ACTIVITYPUB_ENABLED=True, ACTIVITYPUB_DOMAIN="https://example.com")
class AskingCostsTheSameTests(TestCase):
    """Whether a series asks first is read once, however many evenings are under it."""

    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user("alice", password="pwd")
        cls.show = TvShow.objects.create(tmdb_id=2, title="Long")
        cls.season = TvSeason.objects.create(show=cls.show, season_number=1, episode_count=6)
        cls.episodes = [
            TvEpisode.objects.create(season=cls.season, episode_number=n) for n in range(1, 7)
        ]

    def evenings(self, count):
        for n in range(count):
            catch_up(
                self.user,
                [self.episodes[n]],
                watched_date=timezone.now() - timedelta(days=40 + n),
            )

    def queries(self):
        with CaptureQueriesContext(connection) as captured:
            old_post_under(self.user, self.show)
        return len(captured)

    def test_more_evenings_cost_no_more_queries(self):
        self.evenings(1)
        one = self.queries()
        self.evenings(4)

        self.assertEqual(self.queries(), one)
