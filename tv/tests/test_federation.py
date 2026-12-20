"""A TV entry federates the way a film does."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from fedi.cards import build_card
from fedi.models import FediActivity, FediFollower, FediRemoteActor
from fedi.services.remote_sync import _store
from fedi.services.standings import absorb_removal
from fedi.services.tv import (
    forget_remote_tv_review,
    tv_subject_label,
    upsert_remote_tv_review,
)
from fedi.tasks import deliver_activity
from moviebuff.shelf_rows import CORRECTION_WINDOW
from tv.models import (
    FediRemoteTvReview,
    TvEpisode,
    TvProgress,
    TvSeason,
    TvShow,
    TvWatch,
    TvWatchlist,
)
from tv.selectors import in_watchlist, progress_state, subject_history
from tv.services.notes import STATE_VERBS
from tv.services.progress import clear_progress, recompute_progress, set_progress
from tv.services.removals import unmark_watched
from tv.services.viewings import quick_watch, set_watched
from tv.services.watchlist import clear_watchlist, set_watchlist
from tv.tests.factories import logged_watch, rewritten


class StandingVerbTests(SimpleTestCase):
    def test_every_standing_a_series_can_take_opens_its_note_with_a_verb(self):
        for state, _ in TvProgress.STATE_CHOICES:
            with self.subTest(state=state):
                self.assertIn(state, STATE_VERBS)


# Zone pinned: assertions name a day, and an evening is already the next day far east.
@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    TIME_ZONE="Europe/Paris",
)
class TvEntryFederationTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user("alice", password="pwd")
        cls.show = TvShow.objects.create(
            tmdb_id=1396, title="Breaking Bad", tmdb_poster_path="/bb.jpg"
        )
        cls.season = TvSeason.objects.create(show=cls.show, season_number=1)
        cls.e1 = TvEpisode.objects.create(season=cls.season, episode_number=1, name="Pilot")
        cls.e2 = TvEpisode.objects.create(
            season=cls.season, episode_number=2, name="Cat's in the Bag..."
        )

    def activities(self):
        return FediActivity.objects.filter(actor=self.user.fediactor)

    def age_out(self, entry):
        """Push a row's timestamp back past the correction window."""
        column = "added_date" if hasattr(entry, "added_date") else "updated_at"
        long_ago = timezone.now() - CORRECTION_WINDOW - timedelta(minutes=1)
        type(entry).objects.filter(pk=entry.pk).update(**{column: long_ago})
        # The hour runs from the post, where there is one.
        FediActivity.objects.filter(pk=entry.activity_id).update(created_at=long_ago)
        entry.refresh_from_db()

    def object_of(self, activity):
        return activity.payload["object"]

    def test_a_review_says_its_language_and_the_sentence_follows_it(self):
        set_watched(self.user, self.show, review="Chef-d'œuvre.", language="fr", spoiler=True)

        note = self.object_of(self.activities().get())
        self.assertEqual(note["contentMap"], {"fr": note["content"]})
        self.assertTrue(note["content"].startswith("<p>Vu <a"), note["content"])
        self.assertEqual(note["summary"], "Spoiler : Breaking Bad")

    def test_naming_the_language_of_words_already_out_publishes_it(self):
        set_watched(self.user, self.show, review="Chef-d'œuvre.")
        set_watched(self.user, self.show, review="Chef-d'œuvre.", language="fr")

        activity = self.activities().get()
        self.assertEqual(activity.type, "Update")
        self.assertEqual(self.object_of(activity)["contentMap"]["fr"][:6], "<p>Vu ")

    def test_a_viewing_without_words_says_no_language(self):
        set_watched(self.user, self.show, language="fr")

        note = self.object_of(self.activities().get())
        self.assertNotIn("contentMap", note)
        self.assertTrue(note["content"].startswith("<p>Watched <a"), note["content"])

    def test_marking_a_show_watched_emits_one_public_note(self):
        set_watched(self.user, self.show)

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
        self.assertEqual(note["attachment"][0]["name"], "Poster: Breaking Bad")

    def test_marking_watched_ticks_the_episodes_without_a_note_each(self):
        set_watched(self.user, self.show, episodes_watched=[self.e1, self.e2])

        # One activity: the show's viewing. The episode ticks raise none of their
        # own, so a whole season binged is a single note on the wire.
        self.assertEqual(self.activities().count(), 1)
        self.assertEqual(self.object_of(self.activities().get())["tv"]["type"], "show")
        # But the episodes are logged, so progress reads them.
        self.assertEqual(TvWatch.objects.filter(user=self.user, episode__isnull=False).count(), 2)

    def test_setting_the_watched_progress_by_hand_stays_silent(self):
        # The invariant the whole design turns on: a watched standing rides with a
        # viewing, which is the note; the progress row raises none of its own.
        set_progress(self.user, self.show, TvProgress.WATCHED)
        self.assertEqual(self.activities().count(), 0)

    def test_clearing_a_child_keeps_the_parent_note(self):
        set_watched(self.user, self.show, episodes_watched=[self.e1, self.e2])
        note_id = self.object_of(self.activities().get())["id"]

        # Re-open the picker with one episode cleared.
        set_watched(
            self.user,
            self.show,
            episodes_watched=[self.e1],
            episodes_unwatched=[self.e2],
        )

        # Still exactly one activity, still the show's note, its identity untouched.
        self.assertEqual(self.activities().count(), 1)
        self.assertEqual(self.object_of(self.activities().get())["id"], note_id)
        # The cleared episode's silent tick is gone; the kept one stays.
        self.assertFalse(TvWatch.objects.filter(user=self.user, episode=self.e2).exists())
        self.assertTrue(TvWatch.objects.filter(user=self.user, episode=self.e1).exists())

    def test_unmarking_watched_deletes_the_viewing_note(self):
        set_watched(self.user, self.show, episodes_watched=[self.e1, self.e2])
        note_id = self.object_of(self.activities().get())["id"]

        unmark_watched(self.user, self.show)

        activity = self.activities().get()
        self.assertEqual(activity.type, "Delete")
        self.assertEqual(activity.payload["object"], {"id": note_id, "type": "Tombstone"})
        # Withdrawn, and addressed to whoever the note was for.
        self.assertIsNotNone(activity.deleted_at)
        self.assertEqual(activity.visibility, "public")
        # The viewing is fully retracted: ticks and progress standing go with it.
        self.assertFalse(TvWatch.objects.filter(user=self.user).exists())
        self.assertIsNone(progress_state(self.user, self.show))

    def test_a_graded_episode_goes_with_the_show_it_is_under(self):
        set_watched(self.user, self.show, episodes_watched=[self.e1, self.e2])
        TvWatch.objects.filter(user=self.user, episode=self.e1).update(rating=4.5)

        unmark_watched(self.user, self.show)

        self.assertFalse(TvWatch.objects.filter(user=self.user, episode=self.e1).exists())
        self.assertFalse(TvWatch.objects.filter(user=self.user, episode=self.e2).exists())

    def test_changing_a_progress_standing_says_it_in_a_new_note(self):
        set_progress(self.user, self.show, TvProgress.WATCHING)
        first = self.object_of(self.activities().get())
        self.assertEqual(first["watchState"], "progress")
        # Past the hour: a "Watching" dropped sooner was a false start, and goes.
        self.age_out(TvProgress.objects.get(user=self.user, show=self.show))

        set_progress(self.user, self.show, TvProgress.DROPPED)

        self.assertEqual(self.activities().count(), 2)
        self.assertEqual({a.type for a in self.activities()}, {"Create"})
        said = {self.object_of(a)["id"]: self.object_of(a)["watchState"] for a in self.activities()}
        self.assertEqual(said[first["id"]], "progress")
        self.assertEqual(sorted(said.values()), ["dropped", "progress"])

    def test_a_series_given_up_on_after_it_was_claimed_stays_given_up_on_when_regraded(self):
        set_watched(self.user, self.show, rating=3.5)
        set_progress(self.user, self.show, TvProgress.DROPPED)
        viewing = TvWatch.objects.get(user=self.user, show=self.show)

        rewritten(viewing, rating=4.5)

        viewing.refresh_from_db()
        self.assertEqual(self.object_of(viewing.activity)["watchState"], "dropped")

    def test_the_two_axes_each_raise_a_note_of_their_own(self):
        set_watchlist(self.user, self.show)
        set_progress(self.user, self.show, TvProgress.WATCHING)

        self.assertEqual(self.activities().count(), 2)
        self.assertEqual({a.type for a in self.activities()}, {"Create"})
        self.assertEqual(
            sorted(self.object_of(a)["watchState"] for a in self.activities()),
            ["progress", "wishlist"],
        )

    def test_clearing_the_watchlist_leaves_its_note_where_it_was_published(self):
        set_watchlist(self.user, self.show)
        activity = self.activities().get()
        note_id = self.object_of(activity)["id"]
        self.age_out(TvWatchlist.objects.get(user=self.user, show=self.show))

        clear_watchlist(self.user, self.show)

        activity.refresh_from_db()
        self.assertEqual(activity.type, "Create")
        self.assertEqual(activity.visibility, "public")
        self.assertIsNone(activity.deleted_at)
        self.assertEqual(self.object_of(activity)["id"], note_id)

    def test_taking_it_off_the_list_tells_the_peers_without_touching_the_note(self):
        set_watchlist(self.user, self.show)
        self.age_out(TvWatchlist.objects.get(user=self.user, show=self.show))

        clear_watchlist(self.user, self.show)

        removal = self.activities().get(type="Remove")
        self.assertEqual(
            removal.payload["object"], "https://example.com" + self.show.get_absolute_url()
        )
        self.assertTrue(removal.payload["target"].endswith("/shelf/wishlist"))
        # Two activities and one note: nothing was unsaid to say this.
        self.assertEqual(self.activities().filter(type="Create").count(), 1)

    def test_a_slip_takes_its_note_down_and_says_nothing_else(self):
        set_watchlist(self.user, self.show)

        clear_watchlist(self.user, self.show)

        self.assertFalse(self.activities().filter(type="Remove").exists())
        self.assertEqual(self.activities().get().type, "Delete")

    def test_a_counted_standing_going_away_tells_nobody(self):
        # Nobody said it, so there is nothing to unsay and no shelf they were
        # told about — the viewings underneath are the only statement.
        quick_watch(self.user, self.e1)
        row = TvProgress.objects.get(user=self.user, show=self.show)
        self.assertTrue(row.derived)
        self.age_out(row)

        clear_progress(self.user, self.show)

        self.assertFalse(self.activities().filter(type="Remove").exists())

    def test_a_watchlist_entry_taken_back_at_once_takes_its_note_with_it(self):
        set_watchlist(self.user, self.show)
        activity = self.activities().get()

        clear_watchlist(self.user, self.show)

        activity.refresh_from_db()
        self.assertEqual(activity.type, "Delete")
        self.assertIsNotNone(activity.deleted_at)
        # Nothing is left on the shelf, and nothing is left in the history either.
        self.assertFalse(TvWatchlist.objects.filter(user=self.user, show=self.show).exists())

    def test_a_list_entry_taken_back_late_is_kept_as_history(self):
        set_watchlist(self.user, self.show)
        entry = TvWatchlist.objects.get(user=self.user, show=self.show)
        self.age_out(entry)

        clear_watchlist(self.user, self.show)

        entry.refresh_from_db()
        self.assertIsNotNone(entry.removed_at)
        self.assertFalse(in_watchlist(self.user, self.show))

    def test_asking_for_the_note_to_go_takes_it_down_however_old_it_is(self):
        set_watchlist(self.user, self.show)
        activity = self.activities().get()
        self.age_out(TvWatchlist.objects.get(user=self.user, show=self.show))

        clear_watchlist(self.user, self.show, forget=True)

        activity.refresh_from_db()
        self.assertEqual(activity.type, "Delete")
        self.assertFalse(TvWatchlist.objects.filter(user=self.user, show=self.show).exists())

    def test_a_watchlist_entry_carries_the_wishlist_state_on_the_wire(self):
        set_watchlist(self.user, self.show)
        self.assertEqual(self.object_of(self.activities().get())["watchState"], "wishlist")

    def test_logging_an_episode_emits_a_completed_viewing(self):
        quick_watch(self.user, self.e1)

        note = self.object_of(self.activities().get())
        # The episode itself: seen, and that is the whole of what it can be.
        self.assertEqual(note["watchState"], "complete")
        self.assertIn("startTime", note)
        self.assertEqual(
            note["tv"],
            {
                "type": "episode",
                "tmdb_id": 1396,
                "season_number": 1,
                "episode_number": 1,
                # Where the season stands, which is what a card puts its badge
                # beside — the title on a TV card is the series at every level.
                "stands": "progress",
            },
        )
        # A catalogue files no episode: it is told about the season instead.
        self.assertEqual(note["tag"][0]["type"], "TVSeason")
        self.assertTrue(note["tag"][0]["href"].endswith(self.season.get_absolute_url()))
        # Named for the episode all the same: it is what a reply or a
        # notification about the post says it is about.
        self.assertEqual(note["tag"][0]["name"], tv_subject_label(self.e1, "episode"))
        self.assertEqual(
            [(piece["type"], piece["status"]) for piece in note["relatedWith"]],
            [("Status", "progress")],
        )
        self.assertEqual(note["relatedWith"][0]["withRegardTo"], note["tag"][0]["href"])
        self.assertEqual(note["attachment"][0]["name"], "Poster: Breaking Bad")

    def test_the_episode_that_completes_a_season_tells_a_catalogue_it_is_seen(self):
        # Seen whole once every episode is, whichever came last — and the grade
        # given to that one episode is not the season's.
        now = timezone.now()
        logged_watch(user=self.user, episode=self.e2, watched_date=now)
        logged_watch(user=self.user, episode=self.e1, watched_date=now, rating=4.0)

        note = self.object_of(self.activities().order_by("pk").last())

        self.assertEqual(note["tv"]["episode_number"], 1)
        self.assertEqual(note["rating"], 4.0)
        self.assertEqual(
            [(piece["type"], piece["status"]) for piece in note["relatedWith"]],
            [("Status", "complete")],
        )

    def test_moving_a_viewing_to_another_day_updates_its_note(self):
        logged = datetime(2026, 8, 17, 19, 41, tzinfo=UTC)
        set_watched(self.user, self.season, watched_date=logged)
        note = self.object_of(self.activities().get())
        self.assertTrue(note["startTime"].startswith("2026-08-17"))

        set_watched(self.user, self.season, watched_date=datetime(2026, 1, 11, tzinfo=UTC))

        activity = self.activities().get()
        self.assertEqual(activity.type, "Update")
        note = self.object_of(activity)
        self.assertTrue(note["startTime"].startswith("2026-01-11"))
        self.assertIn("2026-01-11", note["content"])

    def test_relogging_the_same_episode_updates_one_note(self):
        quick_watch(self.user, self.e1)
        quick_watch(self.user, self.e1)
        self.assertEqual(self.activities().filter(type__in=["Create", "Update"]).count(), 1)

    def test_a_season_seen_in_part_names_the_episodes_it_covered(self):
        # "Watched Season 1" over two of its three episodes would claim it
        # finished, and its card would read like a bare "Watching".
        TvEpisode.objects.create(season=self.season, episode_number=3)

        set_watched(self.user, self.season, episodes_watched=[self.e1, self.e2])

        note = self.object_of(self.activities().get())
        self.assertEqual(note["watchState"], "progress")
        self.assertEqual(note["tv"]["watched"], [{"season_number": 1, "first": 1, "last": 2}])
        self.assertIn("Watched S01E01–E02 of", note["content"])
        self.assertEqual(build_card(note)["details"]["episode_spans"], note["tv"]["watched"])

    def test_a_season_seen_whole_names_no_episodes(self):
        for mark in (
            lambda: set_watched(self.user, self.season, episodes_watched=[self.e1, self.e2]),
            lambda: quick_watch(self.user, self.season),
        ):
            with self.subTest(mark=mark):
                TvWatch.all_viewings.filter(user=self.user).delete()
                TvProgress.objects.filter(user=self.user).delete()
                FediActivity.objects.all().delete()

                mark()

                note = self.object_of(self.activities().get())
                self.assertEqual(note["watchState"], "complete")
                self.assertNotIn("watched", note["tv"])
                self.assertTrue(note["content"].startswith("<p>Watched <a"))

    def test_episodes_already_ticked_in_an_evening_are_named_too(self):
        TvEpisode.objects.create(season=self.season, episode_number=3)
        quick_watch(self.user, self.e1)
        quick_watch(self.user, self.e2)

        set_watched(self.user, self.season, episodes_watched=[self.e1, self.e2], rating=4.0)

        viewing = TvWatch.objects.get(user=self.user, season=self.season)
        self.assertIn("Watched S01E01–E02 of", self.object_of(viewing.activity)["content"])

    def test_a_rewatch_under_way_names_the_season_not_its_episodes(self):
        set_watched(self.user, self.season, episodes_watched=[self.e1, self.e2])
        set_progress(self.user, self.season, TvProgress.WATCHING)
        viewing = TvWatch.objects.get(user=self.user, season=self.season)

        rewritten(viewing, rating=4.0)

        viewing.refresh_from_db()
        self.assertNotIn("watched", self.object_of(viewing.activity)["tv"])

    def finish_in_an_evening(self):
        """Finish the season one episode at a time, the evening's note saying so."""
        quick_watch(self.user, self.e1)
        quick_watch(self.user, self.e2)
        return self.activities().count()

    def pieces(self, activity):
        return [piece["type"] for piece in self.object_of(activity).get("relatedWith", [])]

    def posted_as(self, subject_field, subject):
        viewing = TvWatch.objects.get(user=self.user, **{subject_field: subject})
        return viewing, self.object_of(viewing.activity)

    def test_grading_a_season_already_finished_posts_a_rating(self):
        before = self.finish_in_an_evening()

        set_watched(self.user, self.season, episodes_watched=[self.e1, self.e2], rating=3.5)

        self.assertEqual(self.activities().count(), before + 1)
        viewing, note = self.posted_as("season", self.season)
        self.assertTrue(note["content"].startswith("<p>Rated <a"))
        self.assertIn("3.5/5", note["content"].split("<br>")[0])
        self.assertNotIn("#Watched", note["content"])
        self.assertEqual(note["tv"]["post"], "rating")
        # A catalogue keeps its mark finished whatever this server says on top.
        self.assertEqual(self.pieces(viewing.activity), ["Status", "Rating"])
        self.assertEqual(note["watchState"], "complete")
        self.assertEqual(build_card(note)["afterwards"], "rating")
        rows = subject_history(self.season, self.user)
        self.assertEqual([r["state"] for r in rows if r["kind"] == "watch"], ["rating"])

    def test_words_on_a_series_already_finished_post_a_review(self):
        self.finish_in_an_evening()

        set_watched(self.user, self.show, episodes_watched=[self.e1, self.e2], review="Superb.")

        viewing, note = self.posted_as("show", self.show)
        self.assertTrue(note["content"].startswith("<p>Reviewed <a"))
        self.assertEqual(note["tv"]["post"], "review")
        self.assertEqual(self.pieces(viewing.activity), ["Status", "Comment"])
        self.assertEqual(build_card(note)["afterwards"], "review")

    def test_the_episodes_a_season_covered_are_named_in_the_reviews_language(self):
        TvEpisode.objects.create(season=self.season, episode_number=3)

        set_watched(
            self.user,
            self.season,
            episodes_watched=[self.e1, self.e2],
            review="Bien.",
            language="fr",
        )

        self.assertIn("Vu S01E01–E02 de", self.object_of(self.activities().get())["content"])

    def test_words_after_the_finish_are_posted_in_their_language(self):
        self.finish_in_an_evening()

        set_watched(
            self.user,
            self.show,
            episodes_watched=[self.e1, self.e2],
            review="Superbe.",
            language="fr",
        )

        _viewing, note = self.posted_as("show", self.show)
        self.assertTrue(note["content"].startswith("<p>Critiqué <a"), note["content"])

    def test_a_rating_moved_to_another_day_stays_a_rating(self):
        self.finish_in_an_evening()
        set_watched(self.user, self.season, episodes_watched=[self.e1, self.e2], rating=3.5)
        viewing = TvWatch.objects.get(user=self.user, season=self.season)

        rewritten(viewing, watched_date=datetime(2026, 1, 11, tzinfo=UTC))

        viewing.refresh_from_db()
        self.assertEqual(viewing.activity.type, "Update")
        self.assertEqual(self.object_of(viewing.activity)["tv"]["post"], "rating")

    def test_a_grade_with_no_finish_told_before_it_is_the_finish(self):
        for how in ("import", "by hand", "only me"):
            with self.subTest(how=how):
                TvWatch.all_viewings.filter(user=self.user).delete()
                TvProgress.objects.filter(user=self.user).delete()
                FediActivity.objects.all().delete()
                if how == "import":
                    TvWatch.objects.bulk_create(
                        TvWatch(user=self.user, episode=e, watched_date=timezone.now())
                        for e in (self.e1, self.e2)
                    )
                    set_watched(
                        self.user,
                        self.season,
                        episodes_watched=[self.e1, self.e2],
                        rating=4.0,
                        fill_only=True,
                    )
                elif how == "by hand":
                    set_progress(self.user, self.season, TvProgress.WATCHED)
                    set_watched(self.user, self.season, rating=4.0)
                else:
                    self.finish_in_an_evening()
                    self.activities().update(visibility="direct")
                    set_watched(
                        self.user, self.season, episodes_watched=[self.e1, self.e2], rating=4.0
                    )

                viewing, note = self.posted_as("season", self.season)
                self.assertNotIn("post", note["tv"])
                self.assertTrue(note["content"].startswith("<p>Watched"))

    def test_one_tap_after_an_episode_alone_still_tells_the_season_finished(self):
        # The evening of one episode says "complete" about that episode, never
        # about its season: the tap that finishes the season has to speak.
        quick_watch(self.user, self.e1)

        quick_watch(self.user, self.season)

        viewing, note = self.posted_as("season", self.season)
        self.assertEqual(note["watchState"], "complete")
        self.assertNotIn("post", note["tv"])

    def test_a_series_with_a_season_never_told_finished_is_finished_by_its_grade(self):
        self.finish_in_an_evening()
        second = TvSeason.objects.create(show=self.show, season_number=2)
        e3 = TvEpisode.objects.create(season=second, episode_number=1)
        TvWatch.objects.bulk_create(
            [TvWatch(user=self.user, episode=e3, watched_date=timezone.now())]
        )
        recompute_progress(self.user, e3)

        set_watched(self.user, self.show, rating=4.0)

        viewing, note = self.posted_as("show", self.show)
        self.assertNotIn("post", note["tv"])

    def test_widening_a_rating_to_readers_never_told_the_finish_makes_it_the_finish(self):
        self.finish_in_an_evening()
        self.activities().update(visibility="followers")
        set_watched(
            self.user,
            self.season,
            episodes_watched=[self.e1, self.e2],
            rating=3.5,
            visibility="followers",
        )
        viewing, note = self.posted_as("season", self.season)
        self.assertEqual(note["tv"]["post"], "rating")

        set_watched(
            self.user,
            self.season,
            episodes_watched=[self.e1, self.e2],
            rating=3.5,
            visibility="public",
        )

        viewing, note = self.posted_as("season", self.season)
        self.assertNotIn("post", note["tv"])

    def test_grading_with_no_picker_after_finishing_posts_a_rating(self):
        self.finish_in_an_evening()

        viewing = logged_watch(
            user=self.user, season=self.season, watched_date=timezone.now(), rating=4.0
        )

        viewing.refresh_from_db()
        self.assertEqual(self.object_of(viewing.activity)["tv"]["post"], "rating")

    def test_emptying_a_rating_takes_its_post_down_for_good(self):
        before = self.finish_in_an_evening()
        set_watched(self.user, self.season, episodes_watched=[self.e1, self.e2], rating=3.5)
        viewing = TvWatch.objects.get(user=self.user, season=self.season)
        rating = viewing.activity

        set_watched(self.user, self.season, episodes_watched=[self.e1, self.e2], rating=None)

        rating.refresh_from_db()
        viewing.refresh_from_db()
        self.assertEqual(rating.type, "Delete")
        self.assertIsNone(viewing.activity)
        # Moving the bare viewing that is left says nothing: the evening already
        # told the season was finished.
        rewritten(viewing, watched_date=datetime(2026, 1, 11, tzinfo=UTC))
        self.assertEqual(self.activities().exclude(type="Delete").count(), before)

    def test_unticking_while_grading_is_no_rating(self):
        self.finish_in_an_evening()

        set_watched(
            self.user,
            self.season,
            episodes_watched=[self.e1],
            episodes_unwatched=[self.e2],
            rating=3.0,
        )

        viewing, note = self.posted_as("season", self.season)
        self.assertEqual(note["watchState"], "progress")
        self.assertNotIn("post", note["tv"])

    def test_finishing_a_season_with_a_grade_is_still_a_finish(self):
        for earlier in ("nothing", "a viewing of the whole season"):
            with self.subTest(earlier=earlier):
                TvWatch.all_viewings.filter(user=self.user).delete()
                TvProgress.objects.filter(user=self.user).delete()
                FediActivity.objects.all().delete()
                if earlier != "nothing":
                    quick_watch(self.user, self.season)

                set_watched(self.user, self.season, episodes_watched=[self.e1, self.e2], rating=4.0)

                viewing, note = self.posted_as("season", self.season)
                self.assertNotIn("post", note["tv"])
                self.assertEqual(self.pieces(viewing.activity), ["Status", "Rating"])
                self.assertTrue(note["content"].startswith("<p>Watched"))

    def test_ticking_more_of_a_season_rewrites_the_episodes_its_note_names(self):
        TvEpisode.objects.create(season=self.season, episode_number=3)
        day = datetime(2026, 11, 15, 20, tzinfo=UTC)
        set_watched(self.user, self.season, episodes_watched=[self.e1], watched_date=day)

        set_watched(self.user, self.season, episodes_watched=[self.e1, self.e2], watched_date=day)

        activity = self.activities().get()
        self.assertEqual(activity.type, "Update")
        self.assertEqual(
            self.object_of(activity)["tv"]["watched"],
            [{"season_number": 1, "first": 1, "last": 2}],
        )

    def test_a_viewing_moments_after_watching_takes_the_watching_note_down(self):
        # One gesture in two presses: followers get one post about the season,
        # not two a few seconds apart.
        TvEpisode.objects.create(season=self.season, episode_number=3)
        set_progress(self.user, self.season, TvProgress.WATCHING)
        watching = self.activities().get()

        set_watched(self.user, self.season, episodes_watched=[self.e1, self.e2])

        watching.refresh_from_db()
        self.assertEqual(watching.type, "Delete")
        self.assertEqual(self.activities().filter(type="Create").count(), 1)
        standing = TvProgress.objects.get(user=self.user, season=self.season)
        self.assertEqual((standing.state, standing.derived), (TvProgress.WATCHING, False))
        self.assertIsNone(standing.activity)

    def test_finishing_moments_after_watching_takes_the_watching_note_down(self):
        set_progress(self.user, self.season, TvProgress.WATCHING)
        watching = self.activities().get()

        set_watched(self.user, self.season, episodes_watched=[self.e1, self.e2])

        watching.refresh_from_db()
        self.assertEqual(watching.type, "Delete")
        standing = TvProgress.objects.get(user=self.user, season=self.season)
        self.assertEqual(standing.state, TvProgress.WATCHED)
        # Nor does the series, counted watched with it, claim the note.
        self.assertFalse(
            TvProgress.objects.filter(user=self.user).exclude(ap_object_id="").exists()
        )

    def test_one_tap_on_a_season_moments_after_watching_takes_the_watching_note_down(self):
        set_progress(self.user, self.season, TvProgress.WATCHING)
        watching = self.activities().get()

        quick_watch(self.user, self.season)

        watching.refresh_from_db()
        self.assertEqual(watching.type, "Delete")

    def test_an_episode_moments_after_watching_takes_the_watching_note_down(self):
        TvEpisode.objects.create(season=self.season, episode_number=3)
        set_progress(self.user, self.season, TvProgress.WATCHING)
        watching = self.activities().get()

        quick_watch(self.user, self.e1)

        watching.refresh_from_db()
        self.assertEqual(watching.type, "Delete")

    def test_an_evening_that_finishes_the_season_takes_the_watching_note_down(self):
        # The evening's tick finishes the season, which moves the standing on
        # and lets go of its note before the evening's own note is written.
        self.e2.delete()
        set_progress(self.user, self.season, TvProgress.WATCHING)
        watching = self.activities().get()

        quick_watch(self.user, self.e1)

        watching.refresh_from_db()
        self.assertEqual(watching.type, "Delete")
        self.assertEqual(progress_state(self.user, self.season), TvProgress.WATCHED)

    def test_a_viewing_of_the_past_kept_from_feeds_leaves_the_watching_note(self):
        # Followers would watch the post go with nothing in its place: a record
        # of the past is delivered to nobody.
        set_progress(self.user, self.season, TvProgress.WATCHING)
        watching = self.activities().get()
        long_ago = timezone.now() - timedelta(days=400)

        set_watched(
            self.user, self.season, episodes_watched=[self.e1], watched_date=long_ago, sent=False
        )

        watching.refresh_from_db()
        self.assertEqual(watching.type, "Create")

    def test_correcting_an_older_viewing_leaves_a_later_watching_note(self):
        # A rewatch begun after the season was finished: grading that old viewing
        # says nothing new, and its note predates the "Watching".
        set_watched(self.user, self.season, episodes_watched=[self.e1, self.e2])
        set_progress(self.user, self.season, TvProgress.WATCHING)
        watching = self.activities().get(payload__object__watchState="progress")
        viewing = TvWatch.objects.get(user=self.user, season=self.season)

        rewritten(viewing, rating=4.0)

        watching.refresh_from_db()
        self.assertEqual(watching.type, "Create")

    def test_a_watching_note_older_than_the_window_stays(self):
        set_progress(self.user, self.season, TvProgress.WATCHING)
        watching = self.activities().get()
        long_ago = timezone.now() - CORRECTION_WINDOW - timedelta(minutes=1)
        FediActivity.objects.filter(pk=watching.pk).update(created_at=long_ago)

        set_watched(self.user, self.season, episodes_watched=[self.e1])

        watching.refresh_from_db()
        self.assertEqual(watching.type, "Create")
        self.assertEqual(self.activities().filter(type="Create").count(), 2)

    def test_a_viewing_kept_from_some_readers_leaves_the_watching_note(self):
        # Followers only, after a public "Watching": a stranger who read the
        # first would see it go and be told nothing in its stead.
        set_progress(self.user, self.season, TvProgress.WATCHING)
        watching = self.activities().get()

        set_watched(self.user, self.season, episodes_watched=[self.e1], visibility="followers")

        watching.refresh_from_db()
        self.assertEqual(watching.type, "Create")

    def test_watched_set_by_hand_moments_after_watching_was_a_false_start(self):
        set_progress(self.user, self.season, TvProgress.WATCHING)
        watching = self.activities().get()

        set_progress(self.user, self.season, TvProgress.WATCHED)

        watching.refresh_from_db()
        self.assertEqual(watching.type, "Delete")
        standing = TvProgress.objects.get(user=self.user, season=self.season)
        self.assertEqual(standing.ap_object_id, "")


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    TIME_ZONE="Europe/Paris",
)
class TvFanoutGateTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user("bob", password="pwd")
        cls.show = TvShow.objects.create(tmdb_id=1, title="Show")
        aired = timezone.localdate() - timedelta(days=60)
        cls.season = TvSeason.objects.create(
            show=cls.show, season_number=1, episode_count=3, air_date=aired
        )
        cls.episodes = [
            TvEpisode.objects.create(season=cls.season, episode_number=n, air_date=aired)
            for n in (1, 2, 3)
        ]
        cls.follower = FediFollower.objects.create(
            actor=cls.user.fediactor,
            remote_actor_id="https://peer.example/users/carol",
            inbox="https://peer.example/users/carol/inbox",
            state=FediFollower.ACCEPTED,
        )

    def sends(self, gesture) -> list[tuple[int, int]]:
        """Run ``gesture`` to its commit: one (activity, follower) pair per send it queued."""
        with (
            patch("fedi.tasks.deliver_activity.delay") as queued,
            self.captureOnCommitCallbacks(execute=True),
        ):
            gesture()
        return [call.args[:2] for call in queued.call_args_list]

    def post(self, name, level, subject, **data):
        return lambda: self.client.post(reverse(name, args=[level, subject.id]), data)

    def test_a_viewing_is_fanned_out(self):
        with (
            patch("fedi.utils.enqueue_fanout") as fanout,
            self.captureOnCommitCallbacks(execute=True),
        ):
            set_watched(self.user, self.show)
        fanout.assert_called_once()

    def test_a_gesture_sends_its_activity_once_to_each_inbox(self):
        self.client.force_login(self.user)
        evening = timezone.now() - timedelta(hours=3)
        with patch("django.utils.timezone.now", return_value=evening):
            for episode in self.episodes:
                self.sends(self.post("tv_quick_watch", "episode", episode))
        graded = {"rating": "4.0", "visibility": "public", "date_order": "ymd"}
        that_day = timezone.localtime(evening).date()
        self.sends(
            self.post("tv_log", "season", self.season, watched_date=that_day.isoformat(), **graded)
        )
        the_day_before = (that_day - timedelta(days=1)).isoformat()

        for level, subject, picked in (
            ("season", self.season, {"episode": [e.id for e in self.episodes]}),
            ("show", self.show, {"season": [self.season.season_number]}),
        ):
            with self.subTest(level=level):
                sent = self.sends(
                    self.post(
                        "tv_mark_watched",
                        level,
                        subject,
                        watched_date=the_day_before,
                        **graded,
                        **picked,
                    )
                )

                graded_note = subject.watches.get(user=self.user, rating=4.0).activity_id
                self.assertEqual(sent, [(graded_note, self.follower.pk)])

    def test_a_note_rewritten_after_it_reached_a_peer_reaches_it_again(self):
        the_day_before = timezone.now() - timedelta(days=1)
        answered = SimpleNamespace(status_code=202, text="")

        with patch("fedi.tasks.post_activity", return_value=answered) as posted:
            for gesture in (
                lambda: set_watched(self.user, self.show),
                lambda: set_watched(self.user, self.show, watched_date=the_day_before),
            ):
                for activity_id, follower_id in self.sends(gesture):
                    deliver_activity(activity_id, follower_id)

        self.assertEqual(
            [call.args[2]["type"] for call in posted.call_args_list], ["Create", "Update"]
        )


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class TvCardRenderingTests(TestCase):
    """A TV entry is drawn as its own card, not left to print its raw sentence."""

    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user("alice", password="pwd")
        cls.show = TvShow.objects.create(
            tmdb_id=1396, title="Breaking Bad", tmdb_poster_path="/bb.jpg"
        )

    def _note(self):
        set_watched(self.user, self.show)
        return FediActivity.objects.get(actor=self.user.fediactor).payload["object"]

    def test_a_tv_note_builds_a_card_from_its_subject(self):
        card = build_card(self._note())
        self.assertEqual(card["headline"], "Breaking Bad")
        self.assertEqual(card["href"], self.show.get_absolute_url())
        self.assertEqual(card["state"], "watched")
        self.assertTrue(card["poster"])
        # The card speaks for itself, so the raw sentence is not shown as well.
        self.assertEqual(card["content_html"], "")

    def test_the_local_feed_shows_the_show_not_its_markup(self):
        set_watched(self.user, self.show)
        body = self.client.get(reverse("local_timeline")).content.decode()
        self.assertIn("Breaking Bad", body)
        self.assertIn(self.show.get_absolute_url(), body)

    def test_the_members_own_activity_tab_shows_the_standing(self):
        set_progress(self.user, self.show, TvProgress.WATCHING)
        self.client.force_login(self.user)
        url = reverse("actor", args=["alice"]) + "?tab=activity"
        body = self.client.get(url).content.decode()
        self.assertIn("Breaking Bad", body)

    def test_a_watchlist_entry_carries_the_watchlist_badge_state(self):
        set_watchlist(self.user, self.show)
        card = build_card(FediActivity.objects.get(actor=self.user.fediactor).payload["object"])
        self.assertEqual(card["state"], "watchlist")

    def test_a_watchlist_entry_draws_the_watchlist_badge_in_the_feed(self):
        set_watchlist(self.user, self.show)
        body = self.client.get(reverse("local_timeline")).content.decode()
        self.assertIn("state-badge state-watchlist", body)


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class TvApServingTests(TestCase):
    """The subject's own address answers with the subject when a peer asks that way."""

    AP = "application/activity+json"

    @classmethod
    def setUpTestData(cls):
        cls.show = TvShow.objects.create(tmdb_id=1396, title="Breaking Bad")
        cls.season = TvSeason.objects.create(show=cls.show, season_number=1)
        cls.episode = TvEpisode.objects.create(season=cls.season, episode_number=1)

    def test_a_show_is_served_as_a_tvshow_and_sets_off_no_tmdb_call(self):
        with patch("tv.views.ensure_show") as ensure:
            response = self.client.get(self.show.get_absolute_url(), HTTP_ACCEPT=self.AP)
        self.assertEqual(response["Content-Type"], "application/activity+json")
        self.assertEqual(response["Cache-Control"], "public, max-age=60, stale-while-revalidate=60")
        data = response.json()
        self.assertEqual(data["type"], "TVShow")
        self.assertEqual(data["tmdb_id"], 1396)
        self.assertIn(self.show.get_absolute_url(), data["id"])
        ensure.assert_not_called()

    def test_a_season_names_the_show_it_is_part_of(self):
        data = self.client.get(self.season.get_absolute_url(), HTTP_ACCEPT=self.AP).json()
        self.assertEqual(data["type"], "TVSeason")
        self.assertEqual(data["seasonNumber"], 1)
        self.assertIn(self.show.get_absolute_url(), data["partOf"])

    def test_an_episode_carries_its_numbers(self):
        data = self.client.get(self.episode.get_absolute_url(), HTTP_ACCEPT=self.AP).json()
        self.assertEqual(data["type"], "TVEpisode")
        self.assertEqual(data["seasonNumber"], 1)
        self.assertEqual(data["episodeNumber"], 1)

    def test_a_browser_still_gets_the_page_varying_on_accept(self):
        response = self.client.get(self.show.get_absolute_url())
        self.assertEqual(response.status_code, 200)
        self.assertIn("Accept", response.headers.get("Vary", ""))


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class TvRemoteIngestionTests(TestCase):
    """A peer's TV entry is filed under the local subject; a film's is left alone."""

    @classmethod
    def setUpTestData(cls):
        cls.show = TvShow.objects.create(tmdb_id=1396, title="Breaking Bad")
        cls.actor = FediRemoteActor.objects.create(
            id="https://peer.example/actors/bob", username="bob", host="peer.example"
        )

    def _tv_note(self, **over):
        note = {
            "id": "https://peer.example/notes/1",
            "type": "Note",
            "tv": {"type": "show", "tmdb_id": 1396},
            "tag": [
                {
                    "type": "TVShow",
                    "href": "https://peer.example/tv/show/9/",
                    "name": "Breaking Bad",
                }
            ],
            "watchState": "complete",
            "rating": 4.5,
            "review": "Great",
            "url": "https://peer.example/notes/1",
            "published": "2026-08-13T10:00:00Z",
        }
        note.update(over)
        return note

    def test_a_peer_entry_is_filed_under_the_local_show(self):
        upsert_remote_tv_review(self.actor, self._tv_note())

        review = FediRemoteTvReview.objects.get(ap_id="https://peer.example/notes/1")
        self.assertEqual(review.show, self.show)
        self.assertEqual(review.rating, 4.5)
        self.assertEqual(review.watch_state, "complete")
        self.assertEqual(review.review, "Great")

    def test_a_peer_entry_keeps_the_language_its_words_are_labelled_with(self):
        upsert_remote_tv_review(self.actor, self._tv_note(contentMap={"pt-BR": "Ótimo"}))

        review = FediRemoteTvReview.objects.get(ap_id="https://peer.example/notes/1")
        self.assertEqual(review.language, "pt")

    def test_an_entry_about_the_series_itself_keeps_no_second_standing(self):
        # ``watch_state`` already says where the series stands; a second copy of
        # it is two fields free to disagree about one thing.
        upsert_remote_tv_review(self.actor, self._tv_note())

        review = FediRemoteTvReview.objects.get(ap_id="https://peer.example/notes/1")
        self.assertEqual(review.stands, "")

    def test_an_episode_viewing_keeps_what_it_said_about_the_series(self):
        season = TvSeason.objects.create(show=self.show, season_number=5, episode_count=16)
        TvEpisode.objects.create(season=season, episode_number=3)
        note = self._tv_note(
            tv={
                "type": "episode",
                "tmdb_id": 1396,
                "season_number": 5,
                "episode_number": 3,
                "stands": "dropped",
            }
        )

        upsert_remote_tv_review(self.actor, note)

        review = FediRemoteTvReview.objects.get(ap_id="https://peer.example/notes/1")
        self.assertEqual(review.watch_state, "complete")
        self.assertEqual(review.stands, "dropped")

    def test_an_edit_replaces_the_same_row(self):
        upsert_remote_tv_review(self.actor, self._tv_note())
        upsert_remote_tv_review(self.actor, self._tv_note(rating=2.0, review="Changed"))

        review = FediRemoteTvReview.objects.get(ap_id="https://peer.example/notes/1")
        self.assertEqual(review.rating, 2.0)
        self.assertEqual(FediRemoteTvReview.objects.count(), 1)

    def test_an_empty_entry_files_nothing(self):
        upsert_remote_tv_review(self.actor, self._tv_note(rating=None, review="", watchState=""))
        self.assertFalse(FediRemoteTvReview.objects.exists())

    def test_a_movie_note_is_not_filed_as_a_tv_review(self):
        movie_note = {
            "id": "https://peer.example/notes/2",
            "type": "Note",
            "movie": {"tmdb_id": 550},
            "tag": [{"type": "Movie", "href": "https://peer.example/movies/details/3/"}],
            "rating": 5.0,
        }
        upsert_remote_tv_review(self.actor, movie_note)
        self.assertFalse(FediRemoteTvReview.objects.exists())

    def test_a_delete_forgets_the_entry(self):
        upsert_remote_tv_review(self.actor, self._tv_note())
        forget_remote_tv_review(self.actor.id, "https://peer.example/notes/1")
        self.assertFalse(FediRemoteTvReview.objects.exists())

    def test_an_edit_from_the_author_spelled_with_a_slash_replaces_the_entry(self):
        upsert_remote_tv_review(self.actor, self._tv_note())
        slashed = FediRemoteActor.objects.create(
            id=f"{self.actor.id}/", username="bob", host="peer.example"
        )

        upsert_remote_tv_review(slashed, self._tv_note(review="Changed"))

        self.assertEqual(FediRemoteTvReview.objects.get().review, "Changed")

    def test_a_delete_spelling_its_author_with_a_slash_forgets_the_entry(self):
        upsert_remote_tv_review(self.actor, self._tv_note())

        forget_remote_tv_review(f"{self.actor.id}/", "https://peer.example/notes/1")

        self.assertFalse(FediRemoteTvReview.objects.exists())

    def test_a_delete_from_another_account_leaves_the_entry(self):
        upsert_remote_tv_review(self.actor, self._tv_note())

        forget_remote_tv_review(
            "https://peer.example/actors/mallory", "https://peer.example/notes/1"
        )

        self.assertTrue(FediRemoteTvReview.objects.exists())

    def test_storing_a_remote_activity_files_its_tv_entry(self):
        payload = {
            "id": "https://peer.example/activities/1",
            "type": "Create",
            "object": self._tv_note(),
        }
        _store(self.actor, payload["id"], payload)
        self.assertTrue(
            FediRemoteTvReview.objects.filter(ap_id="https://peer.example/notes/1").exists()
        )

    def test_a_peer_review_shows_on_the_show_page(self):
        upsert_remote_tv_review(self.actor, self._tv_note())
        body = self.client.get(self.show.get_absolute_url()).content.decode()
        self.assertIn("From other servers", body)
        self.assertIn("Great", body)
        self.assertIn("@bob@peer.example", body)

    def test_a_long_peer_review_is_kept_whole_and_folds_on_the_show_page(self):
        words = " ".join(f"w{number}" for number in range(1000))
        upsert_remote_tv_review(self.actor, self._tv_note(review=words))
        body = self.client.get(self.show.get_absolute_url()).content.decode()
        self.assertIn("long-text-fold", body)
        self.assertIn("w999", body)

    def test_a_peer_grade_with_nothing_written_stays_out_of_the_list(self):
        # A bare grade is a rating: it is counted in the average above, and the
        # section that quotes what peers wrote has nothing to quote.
        upsert_remote_tv_review(self.actor, self._tv_note(review=""))
        body = self.client.get(self.show.get_absolute_url()).content.decode()
        self.assertNotIn("From other servers", body)
        self.assertNotIn("@bob@peer.example", body)


@override_settings(ACTIVITYPUB_ENABLED=True, ACTIVITYPUB_DOMAIN="https://example.com")
class ShelfCollectionTests(TestCase):
    """The other half of an entry's federation: where somebody stands, in one fetch."""

    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user("alice", password="pwd")
        cls.show = TvShow.objects.create(tmdb_id=1396, title="Breaking Bad")
        cls.other = TvShow.objects.create(tmdb_id=1399, title="Game of Thrones")

    def shelf(self, name):
        response = self.client.get(
            reverse("shelf", args=["alice", name]), HTTP_ACCEPT="application/activity+json"
        )
        return response

    def test_a_shelf_lists_what_is_on_it_now(self):
        set_watchlist(self.user, self.show)
        body = self.shelf("wishlist").json()
        self.assertEqual(body["type"], "OrderedCollection")
        self.assertEqual(body["totalItems"], 1)
        self.assertEqual(
            body["orderedItems"], ["https://example.com" + self.show.get_absolute_url()]
        )

    def test_a_shelf_forgets_what_has_been_taken_off_it(self):
        # The whole point: the note stays published, the standing does not.
        set_watchlist(self.user, self.show)
        entry = TvWatchlist.objects.get(user=self.user, show=self.show)
        column, long_ago = "added_date", timezone.now() - CORRECTION_WINDOW - timedelta(minutes=1)
        TvWatchlist.objects.filter(pk=entry.pk).update(**{column: long_ago})
        clear_watchlist(self.user, self.show)
        self.assertEqual(self.shelf("wishlist").json()["totalItems"], 0)

    def test_each_standing_has_its_own_shelf(self):
        set_progress(self.user, self.show, "watching")
        set_progress(self.user, self.other, "dropped")
        self.assertEqual(self.shelf("progress").json()["totalItems"], 1)
        self.assertEqual(self.shelf("dropped").json()["totalItems"], 1)
        self.assertEqual(self.shelf("complete").json()["totalItems"], 0)

    def test_a_word_that_names_no_shelf_is_not_a_shelf(self):
        self.assertEqual(self.shelf("bogus").status_code, 404)


@override_settings(ACTIVITYPUB_ENABLED=True, ACTIVITYPUB_DOMAIN="https://example.com")
class ShelfRemovalIngestionTests(TestCase):
    """What a peer's Remove does here: moves their standing, keeps their words."""

    @classmethod
    def setUpTestData(cls):
        cls.show = TvShow.objects.create(tmdb_id=1396, title="Breaking Bad")
        cls.actor = FediRemoteActor.objects.create(
            id="https://peer.example/actors/bob", username="bob", host="peer.example"
        )

    def entry(self, **over):
        fields = {
            "ap_id": "https://peer.example/notes/1",
            "remote_actor": self.actor,
            "show": self.show,
            "watch_state": "wishlist",
            "rating": None,
            "review": "",
        }
        fields.update(over)
        return FediRemoteTvReview.objects.create(**fields)

    def removal(self, shelf="wishlist", item=None):
        return {
            "type": "Remove",
            "actor": self.actor.id,
            "object": item or ("https://example.com" + self.show.get_absolute_url()),
            "target": f"https://peer.example/users/bob/shelf/{shelf}",
        }

    def test_an_entry_that_was_only_a_standing_goes(self):
        self.entry()
        self.assertEqual(absorb_removal(self.actor.id, self.removal()), 1)
        self.assertFalse(FediRemoteTvReview.objects.exists())

    def test_words_and_a_grade_survive_the_shelf_they_were_on(self):
        # They took it off the list; they did not unwrite what they thought of it.
        self.entry(rating=4.5, review="Great")
        absorb_removal(self.actor.id, self.removal())
        entry = FediRemoteTvReview.objects.get()
        self.assertEqual(entry.watch_state, "")
        self.assertEqual(entry.rating, 4.5)
        self.assertEqual(entry.review, "Great")

    def test_a_removal_from_another_shelf_leaves_this_one_alone(self):
        self.entry()
        self.assertEqual(absorb_removal(self.actor.id, self.removal(shelf="complete")), 0)
        self.assertTrue(FediRemoteTvReview.objects.exists())

    def test_an_item_this_server_does_not_know_costs_nothing(self):
        self.entry()
        self.assertEqual(
            absorb_removal(self.actor.id, self.removal(item="https://example.com/books/17/")), 0
        )

    def test_only_the_actor_that_stands_there_may_step_off(self):
        self.entry()
        self.assertEqual(absorb_removal("https://peer.example/actors/eve", self.removal()), 0)
        self.assertTrue(FediRemoteTvReview.objects.exists())


@override_settings(ACTIVITYPUB_ENABLED=True, ACTIVITYPUB_DOMAIN="https://example.com")
class AnEpisodeNoteSaysWhereTheSeriesStandsTests(TestCase):
    """Every note about an episode says how the series holding it is going."""

    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user("alice", password="pwd")
        cls.show = TvShow.objects.create(tmdb_id=1396, title="Breaking Bad")
        cls.season = TvSeason.objects.create(show=cls.show, season_number=1)
        cls.e1 = TvEpisode.objects.create(season=cls.season, episode_number=1, name="Pilot")
        cls.e2 = TvEpisode.objects.create(season=cls.season, episode_number=2, name="Cat")

    def setUp(self):
        self.client.force_login(self.user)

    def log(self, episode, **over):
        """Fill the log form on an episode, the way the page posts it."""
        fields = {"watched_date": "2026-09-10", "rating": "", "review": ""}
        fields.update(over)
        return self.client.post(reverse("tv_log", args=["episode", episode.pk]), fields)

    def stands_of_the_note_about(self, episode):
        activity = FediActivity.objects.get(
            actor=self.user.fediactor, payload__object__tv__episode_number=episode.episode_number
        )
        return activity.payload["object"]["tv"].get("stands", "")

    def object_of_the_only_activity(self):
        return FediActivity.objects.get(actor=self.user.fediactor).payload["object"]

    def test_the_log_form_says_the_series_is_under_way(self):
        # The first episode of a series the member holds no standing on at all:
        # the standing this note needs is the one this very viewing creates.
        self.log(self.e1)
        self.assertEqual(self.stands_of_the_note_about(self.e1), "progress")

    def test_the_picker_says_the_series_is_under_way(self):
        self.client.post(
            reverse("tv_mark_watched", args=["episode", self.e1.pk]),
            {"watched_date": "2026-09-10", "rating": "", "review": ""},
        )
        self.assertEqual(self.stands_of_the_note_about(self.e1), "progress")

    def test_the_episode_that_finishes_the_season_says_so(self):
        self.log(self.e1)
        self.log(self.e2)
        # The second one completes the season, and its own note is where a peer
        # reads that — not a later one it would have had to wait for.
        self.assertEqual(self.stands_of_the_note_about(self.e2), "complete")

    def test_an_episode_of_a_season_given_up_on_says_it_was_given_up_on(self):
        set_progress(self.user, self.season, TvProgress.DROPPED)
        self.log(self.e1)
        self.assertEqual(self.stands_of_the_note_about(self.e1), "dropped")

    def test_a_note_about_a_season_carries_no_standing_of_its_own(self):
        # The field answers the question an episode cannot. A season's note names
        # the season, and its ``watchState`` already says how far in they are.
        set_watched(self.user, self.season)
        note = self.object_of_the_only_activity()
        self.assertNotIn("stands", note["tv"])
