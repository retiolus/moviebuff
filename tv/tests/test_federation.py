"""A TV mark federates the way a film does: one durable viewing per subject.

Marking a show or a season watched raises a single note — the subject-level
viewing, the analogue of a film's ``Watched`` — while the episodes under it are
ticked off silently, so a binge travels as one activity, not one per episode.
Taking that mark back deletes the note; clearing a child only drops a silent
tick and leaves the parent's note alone. The two standings a member holds — the
watchlist they mean to get to and the progress they have made — are independent
axes, each raising a note of its own; taking a series off the watchlist is the
one retraction that says nothing at all on the wire.

A note is one sentence, said once. It is rewritten only to correct itself — a
grade changed, a date put right, a run of episodes growing — and a different
standing is a different sentence, so it gets a note of its own and leaves the
first where it was published, with whatever has collected under it.
"""

from datetime import UTC, datetime
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse

from fedi.cards import build_card
from fedi.models import FediActivity, FediRemoteActor
from fedi.services.remote_sync import _store
from fedi.services.tv import forget_remote_tv_review, upsert_remote_tv_review
from tv.models import FediRemoteTvReview, TvEpisode, TvProgress, TvSeason, TvShow, TvWatch
from tv.selectors import progress_state
from tv.services import (
    clear_watchlist,
    quick_watch,
    set_progress,
    set_watched,
    set_watchlist,
    unmark_watched,
)


@override_settings(ACTIVITYPUB_ENABLED=True, ACTIVITYPUB_DOMAIN="https://example.com")
class TvMarkFederationTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user("alice", password="pwd")
        self.show = TvShow.objects.create(
            tmdb_id=1396, title="Breaking Bad", tmdb_poster_path="/bb.jpg"
        )
        self.season = TvSeason.objects.create(show=self.show, season_number=1)
        self.e1 = TvEpisode.objects.create(season=self.season, episode_number=1, name="Pilot")
        self.e2 = TvEpisode.objects.create(
            season=self.season, episode_number=2, name="Cat's in the Bag..."
        )

    def activities(self):
        return FediActivity.objects.filter(actor=self.user.fediactor)

    def object_of(self, activity):
        return activity.payload["object"]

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
        self.assertEqual(activity.payload["object"], note_id)
        self.assertEqual(activity.visibility, "deleted")
        # The mark is fully retracted: ticks and progress standing go with it.
        self.assertFalse(TvWatch.objects.filter(user=self.user).exists())
        self.assertIsNone(progress_state(self.user, self.show))

    def test_a_graded_episode_survives_unmarking_the_show(self):
        # A viewing a member graded on its own was a deliberate mark, not part of
        # the sweep, so retracting the show leaves it be.
        set_watched(self.user, self.show, episodes_watched=[self.e1, self.e2])
        TvWatch.objects.filter(user=self.user, episode=self.e1).update(rating=4.5)

        unmark_watched(self.user, self.show)

        self.assertTrue(TvWatch.objects.filter(user=self.user, episode=self.e1).exists())
        self.assertFalse(TvWatch.objects.filter(user=self.user, episode=self.e2).exists())

    def test_changing_a_progress_standing_says_it_in_a_new_note(self):
        # It used to rewrite the same note, because the two standings share a row
        # — a storage fact, not something anybody said. So every reply and boost
        # collected under "Watching" ended up hanging off a post that read
        # "Dropped". A different standing is a different sentence: it gets a post
        # of its own, and the first one stays where it was published.
        set_progress(self.user, self.show, TvProgress.WATCHING)
        first = self.object_of(self.activities().get())
        self.assertEqual(first["watchState"], "progress")

        set_progress(self.user, self.show, TvProgress.DROPPED)

        self.assertEqual(self.activities().count(), 2)
        self.assertEqual({a.type for a in self.activities()}, {"Create"})
        said = {self.object_of(a)["id"]: self.object_of(a)["watchState"] for a in self.activities()}
        self.assertEqual(said[first["id"]], "progress")
        self.assertEqual(sorted(said.values()), ["dropped", "progress"])

    def test_the_two_axes_each_raise_a_note_of_their_own(self):
        # What the split changed: an intention and a fact are two statements, so
        # a series set aside and then started reads as two notes on the wire.
        # While one column held both, the second overwrote the first.
        set_watchlist(self.user, self.show)
        set_progress(self.user, self.show, TvProgress.WATCHING)

        self.assertEqual(self.activities().count(), 2)
        self.assertEqual({a.type for a in self.activities()}, {"Create"})
        self.assertEqual(
            sorted(self.object_of(a)["watchState"] for a in self.activities()),
            ["progress", "wishlist"],
        )

    def test_clearing_the_watchlist_leaves_its_note_where_it_was_published(self):
        # This pinned the opposite before the axes were split: taking a series off
        # the list rewrote its note into a Delete. TvWatchlist has no post_delete
        # receiver at all now — what the member said was true when they said it,
        # so the note stays put on every server holding it.
        set_watchlist(self.user, self.show)
        activity = self.activities().get()
        note_id = self.object_of(activity)["id"]

        clear_watchlist(self.user, self.show)

        self.assertEqual(self.activities().count(), 1)
        activity.refresh_from_db()
        self.assertEqual(activity.type, "Create")
        self.assertEqual(activity.visibility, "public")
        self.assertIsNone(activity.deleted_at)
        self.assertEqual(self.object_of(activity)["id"], note_id)

    def test_a_watchlist_entry_carries_the_wishlist_state_on_the_wire(self):
        set_watchlist(self.user, self.show)
        self.assertEqual(self.object_of(self.activities().get())["watchState"], "wishlist")

    def test_logging_an_episode_emits_a_completed_viewing(self):
        quick_watch(self.user, self.e1)

        note = self.object_of(self.activities().get())
        self.assertEqual(note["watchState"], "complete")
        self.assertIn("startTime", note)
        self.assertEqual(
            note["tv"],
            {"type": "episode", "tmdb_id": 1396, "season_number": 1, "episode_number": 1},
        )
        self.assertEqual(note["tag"][0]["type"], "TVEpisode")

    def test_moving_a_viewing_to_another_day_updates_its_note(self):
        # The bug this guards: only a grade or a review counted as a change, so
        # a date put right afterwards left the note — here and on every server
        # holding it — dated the day the mark was first made.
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
            set_watched(self.user, self.show)
        fanout.assert_called_once()

    def test_fanout_is_held_when_the_member_has_turned_marks_off(self):
        profile = self.user.userprofile
        profile.fedi_rating_review = False
        profile.save(update_fields=["fedi_rating_review"])
        with (
            patch("tv.signals.enqueue_fanout") as fanout,
            self.captureOnCommitCallbacks(execute=True),
        ):
            set_watched(self.user, self.show)
        fanout.assert_not_called()
        # The activity is still recorded locally, for the member's own feed.
        self.assertTrue(FediActivity.objects.filter(actor=self.user.fediactor).exists())


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class TvCardRenderingTests(TestCase):
    """A TV mark is drawn as its own card, not left to print its raw sentence."""

    def setUp(self):
        self.user = get_user_model().objects.create_user("alice", password="pwd")
        self.show = TvShow.objects.create(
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

    def test_the_members_own_activity_tab_shows_the_mark(self):
        set_progress(self.user, self.show, TvProgress.WATCHING)
        self.client.force_login(self.user)
        url = reverse("actor", args=["alice"]) + "?tab=activity"
        body = self.client.get(url).content.decode()
        self.assertIn("Breaking Bad", body)

    def test_a_watchlist_mark_carries_the_watchlist_badge_state(self):
        set_watchlist(self.user, self.show)
        card = build_card(FediActivity.objects.get(actor=self.user.fediactor).payload["object"])
        self.assertEqual(card["state"], "watchlist")

    def test_a_watchlist_mark_draws_the_watchlist_badge_in_the_feed(self):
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

    def setUp(self):
        self.show = TvShow.objects.create(tmdb_id=1396, title="Breaking Bad")
        self.season = TvSeason.objects.create(show=self.show, season_number=1)
        self.episode = TvEpisode.objects.create(season=self.season, episode_number=1)

    def test_a_show_is_served_as_a_tvshow_and_sets_off_no_tmdb_call(self):
        with patch("tv.views.ensure_show") as ensure:
            response = self.client.get(self.show.get_absolute_url(), HTTP_ACCEPT=self.AP)
        self.assertEqual(response["Content-Type"], "application/activity+json")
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
    """A peer's TV mark is filed under the local subject; a film's is left alone."""

    def setUp(self):
        self.show = TvShow.objects.create(tmdb_id=1396, title="Breaking Bad")
        self.actor = FediRemoteActor.objects.create(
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

    def test_a_peer_mark_is_filed_under_the_local_show(self):
        upsert_remote_tv_review(self.actor, self._tv_note())

        review = FediRemoteTvReview.objects.get(ap_id="https://peer.example/notes/1")
        self.assertEqual(review.show, self.show)
        self.assertEqual(review.rating, 4.5)
        self.assertEqual(review.watch_state, "complete")
        self.assertEqual(review.review, "Great")

    def test_an_edit_replaces_the_same_row(self):
        upsert_remote_tv_review(self.actor, self._tv_note())
        upsert_remote_tv_review(self.actor, self._tv_note(rating=2.0, review="Changed"))

        review = FediRemoteTvReview.objects.get(ap_id="https://peer.example/notes/1")
        self.assertEqual(review.rating, 2.0)
        self.assertEqual(FediRemoteTvReview.objects.count(), 1)

    def test_an_empty_mark_files_nothing(self):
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

    def test_a_delete_forgets_the_mark(self):
        upsert_remote_tv_review(self.actor, self._tv_note())
        forget_remote_tv_review("https://peer.example/notes/1")
        self.assertFalse(FediRemoteTvReview.objects.exists())

    def test_storing_a_remote_activity_files_its_tv_mark(self):
        payload = {
            "id": "https://peer.example/activities/1",
            "type": "Create",
            "object": self._tv_note(),
        }
        _store(self.actor, payload["id"], payload)
        self.assertTrue(
            FediRemoteTvReview.objects.filter(ap_id="https://peer.example/notes/1").exists()
        )

    def test_a_peer_mark_shows_on_the_show_page(self):
        upsert_remote_tv_review(self.actor, self._tv_note())
        body = self.client.get(self.show.get_absolute_url()).content.decode()
        self.assertIn("From other servers", body)
        self.assertIn("Great", body)
        self.assertIn("@bob@peer.example", body)

    def test_a_peer_grade_with_nothing_written_stays_out_of_the_list(self):
        # A bare grade is a rating: it is counted in the average above, and the
        # section that quotes what peers wrote has nothing to quote.
        upsert_remote_tv_review(self.actor, self._tv_note(review=""))
        body = self.client.get(self.show.get_absolute_url()).content.decode()
        self.assertNotIn("From other servers", body)
        self.assertNotIn("@bob@peer.example", body)
