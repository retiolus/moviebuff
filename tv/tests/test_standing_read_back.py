"""``tv.0022`` fills the series standing from the activity the pages read.

The column is refilled out of the payloads this server already holds, and a note
is rarely held once: an edit arrives as a second activity carrying the same note
(ActivityPub §6.3), and the word that stands is the one the later arrival
brought — which is what :func:`fedi.selectors.newest_per_note` hands every page
and what the live ingestion wrote over the column as it landed. A backfill that
picked whichever row the database happened to return first would leave the
column disagreeing with the note beside it, on rows nobody would think to check.

The data step is called directly rather than through a
:class:`~django.db.migrations.executor.MigrationExecutor`: it is the head of the
``tv`` history, so the historical models it asks for are the ones the test
database already has, and rewinding the schema to reach it would only put back
what is there.
"""

from importlib import import_module
from unittest.mock import patch

from django.apps import apps
from django.test import TestCase

from fedi.models import FediRemoteActivity, FediRemoteActor
from fedi.selectors import newest_per_note
from tv.models import FediRemoteTvReview, TvEpisode, TvSeason, TvShow

ACTOR_ID = "https://peer.example/users/bob"
NOTE_ID = "https://peer.example/notes/1"

step = import_module("tv.migrations.0022_read_the_series_standing_back")


class TheStandingIsReadOffOneActivityTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.peer = FediRemoteActor.objects.create(
            id=ACTOR_ID, username="bob", host="peer.example", is_moviebuff=True
        )
        cls.show = TvShow.objects.create(tmdb_id=1396, title="Breaking Bad")
        cls.season = TvSeason.objects.create(show=cls.show, season_number=1)
        cls.episode = TvEpisode.objects.create(season=cls.season, episode_number=1)
        cls.entry = FediRemoteTvReview.objects.create(
            ap_id=NOTE_ID, remote_actor=cls.peer, episode=cls.episode, watch_state="complete"
        )
        cls.counter = 0

    def activity(self, stands=None, *, type="Create"):
        """Store one more activity carrying the same note, newest last."""
        self.counter += 1
        subject = {"type": "episode", "tmdb_id": 1396, "season_number": 1, "episode_number": 1}
        if stands is not None:
            subject["stands"] = stands
        return FediRemoteActivity.objects.create(
            remote_actor=self.peer,
            ap_id=f"{ACTOR_ID}/act/{self.counter}",
            type=type,
            payload={
                "type": type,
                "object": {
                    "id": NOTE_ID,
                    "type": "Note",
                    "watchState": "complete",
                    "tv": subject,
                },
            },
        )

    def filled(self):
        step.out_of_the_notes(apps, None)
        self.entry.refresh_from_db()
        return self.entry.stands

    def test_the_word_comes_from_the_activity_every_page_reads(self):
        # The same note twice: they said the series was under way, then edited
        # the note to say they had finished it.
        self.activity("progress")
        newest = self.activity("complete", type="Update")

        self.assertEqual(self.filled(), "complete")
        # Not by luck of the row order: that is the activity the rest of the
        # code keeps for this note, and the only one it ever shows.
        self.assertEqual(newest_per_note(FediRemoteActivity.objects.all()).get(), newest)

    def test_where_a_batch_ends_does_not_decide_the_word(self):
        # The fill is written out in batches, and a batch writes what it holds:
        # two activities about one note falling either side of a flush left the
        # first of them standing, while two on the same side left the last. The
        # cut is a size, not a statement about anybody's viewing, and the word
        # must not depend on where it lands.
        self.activity("progress")
        self.activity("complete", type="Update")

        with patch.object(step, "BATCH", 1):
            self.assertEqual(self.filled(), "complete")

    def test_a_word_the_edit_dropped_is_not_put_back(self):
        # The edit is the peer unsaying it. Reaching past that for the older
        # activity that still carries the word would republish, on this server's
        # pages, a standing nobody claims any more.
        self.activity("dropped")
        self.activity(type="Update")

        self.assertEqual(self.filled(), "")

    def test_a_word_already_filled_in_is_left_alone(self):
        # The step is applied on its own and may be run again; a column the live
        # path has since written is not something a backfill gets to revisit.
        self.activity("progress")
        FediRemoteTvReview.objects.filter(pk=self.entry.pk).update(stands="dropped")

        self.assertEqual(self.filled(), "dropped")

    def test_a_note_with_no_standing_on_the_series_leaves_the_column_empty(self):
        self.activity()

        self.assertEqual(self.filled(), "")
