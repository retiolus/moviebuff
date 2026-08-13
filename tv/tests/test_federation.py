"""A TV mark federates the way a film does: one note per subject, updated in place."""

from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings

from fedi.models import FediActivity
from tv.models import TvEpisode, TvSeason, TvShow
from tv.services import clear_shelf, quick_watch, set_shelf


@override_settings(ACTIVITYPUB_ENABLED=True, ACTIVITYPUB_DOMAIN="https://example.com")
class TvMarkFederationTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user("alice", password="pwd")
        self.show = TvShow.objects.create(
            tmdb_id=1396, title="Breaking Bad", tmdb_poster_path="/bb.jpg"
        )
        self.season = TvSeason.objects.create(show=self.show, season_number=1)
        self.episode = TvEpisode.objects.create(
            season=self.season, episode_number=1, name="Pilot"
        )

    def activities(self):
        return FediActivity.objects.filter(actor=self.user.fediactor)

    def object_of(self, activity):
        return activity.payload["object"]

    def test_shelving_a_show_watched_emits_one_public_note(self):
        set_shelf(self.user, self.show, "watched")

        self.assertEqual(self.activities().count(), 1)
        activity = self.activities().get()
        self.assertEqual(activity.type, "Create")
        self.assertEqual(activity.visibility, "public")
        note = self.object_of(activity)
        self.assertEqual(note["type"], "Note")
        self.assertEqual(note["watchState"], "complete")
        self.assertEqual(note["tv"], {"type": "show", "tmdb_id": 1396})
        self.assertEqual(note["tag"][0]["type"], "TVShow")
        self.assertIn(self.show.get_absolute_url(), note["tag"][0]["href"])
        self.assertIn("Breaking Bad", note["content"])

    def test_changing_the_shelf_updates_the_same_note(self):
        set_shelf(self.user, self.show, "watching")
        first = self.object_of(self.activities().get())["id"]
        set_shelf(self.user, self.show, "watched")

        self.assertEqual(self.activities().count(), 1)
        activity = self.activities().get()
        self.assertEqual(activity.type, "Update")
        note = self.object_of(activity)
        self.assertEqual(note["id"], first)
        self.assertEqual(note["watchState"], "complete")
        self.assertIn("updated", note)

    def test_clearing_a_shelf_turns_the_note_into_a_delete(self):
        set_shelf(self.user, self.show, "watched")
        note_id = self.object_of(self.activities().get())["id"]
        clear_shelf(self.user, self.show)

        activity = self.activities().get()
        self.assertEqual(activity.type, "Delete")
        self.assertEqual(activity.payload["object"], note_id)
        self.assertEqual(activity.visibility, "deleted")

    def test_a_wishlist_shelf_carries_the_wishlist_state(self):
        set_shelf(self.user, self.show, "wishlist")
        self.assertEqual(self.object_of(self.activities().get())["watchState"], "wishlist")

    def test_logging_an_episode_emits_a_completed_viewing(self):
        quick_watch(self.user, self.episode)

        note = self.object_of(self.activities().get())
        self.assertEqual(note["watchState"], "complete")
        self.assertIn("startTime", note)
        self.assertEqual(
            note["tv"],
            {"type": "episode", "tmdb_id": 1396, "season_number": 1, "episode_number": 1},
        )
        self.assertEqual(note["tag"][0]["type"], "TVEpisode")

    def test_relogging_the_same_episode_updates_one_note(self):
        quick_watch(self.user, self.episode)
        quick_watch(self.user, self.episode)
        self.assertEqual(self.activities().filter(type__in=["Create", "Update"]).count(), 1)


@override_settings(ACTIVITYPUB_ENABLED=True, ACTIVITYPUB_DOMAIN="https://example.com")
class TvFanoutGateTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user("bob", password="pwd")
        self.show = TvShow.objects.create(tmdb_id=1, title="Show")

    def test_fanout_runs_when_the_switch_is_on(self):
        with (
            patch("tv.signals.enqueue_fanout") as fanout,
            self.captureOnCommitCallbacks(execute=True),
        ):
            set_shelf(self.user, self.show, "watched")
        fanout.assert_called_once()

    def test_fanout_is_held_when_the_member_has_turned_watched_off(self):
        profile = self.user.userprofile
        profile.fedi_watched = False
        profile.save(update_fields=["fedi_watched"])
        with (
            patch("tv.signals.enqueue_fanout") as fanout,
            self.captureOnCommitCallbacks(execute=True),
        ):
            set_shelf(self.user, self.show, "watched")
        fanout.assert_not_called()
        # The activity is still recorded locally, for the member's own feed.
        self.assertTrue(FediActivity.objects.filter(actor=self.user.fediactor).exists())
