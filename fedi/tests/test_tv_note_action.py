"""What a TV entry records, read from the entry and not from its sentence."""

from django.test import SimpleTestCase, TestCase

from fedi.cards import NOTE, note_action
from fedi.models import FediRemoteActivity, FediRemoteActor
from fedi.services.movies import WATCHED, WATCHING, WATCHLIST

SHOW_TAG = {
    "type": "TVShow",
    "href": "https://peer.example/tv/1",
    "name": "Severance",
}


EPISODE_TAG = {
    "type": "TVEpisode",
    "href": "https://peer.example/tv/1/1/3",
    "name": "Severance S01E03",
}


def show_entry(state, *, verb):
    """Return the Note a peer publishes for a show it has put on a shelf."""
    return {
        "id": "https://peer.example/notes/1",
        "type": "Note",
        "content": f'{verb} <a href="https://peer.example/tv/1">Severance</a>.',
        "tv": {"type": "show", "tmdb_id": 95396},
        "tag": [SHOW_TAG],
        "watchState": state,
    }


def episode(stands):
    """Return the Note a peer publishes for one episode ticked off on its own.

    An episode is atomic, so ``watchState`` is "complete" whatever the series is
    doing; where the series stands is what ``tv.stands`` carries beside it.
    """
    obj = {
        "id": "https://peer.example/notes/2",
        "type": "Note",
        "content": 'Watched <a href="https://peer.example/tv/1">Severance S01E03</a>.',
        "tv": {"type": "episode", "tmdb_id": 95396, "season_number": 1, "episode_number": 3},
        "tag": [EPISODE_TAG],
        "watchState": "complete",
    }
    if stands:
        obj["tv"]["stands"] = stands
    return obj


class TvNoteActionTests(SimpleTestCase):
    def test_a_show_meant_to_be_watched_is_a_watchlist_entry(self):
        self.assertEqual(note_action(show_entry("wishlist", verb="Want to watch")), WATCHLIST)

    def test_a_show_watched_through_is_a_viewing(self):
        self.assertEqual(note_action(show_entry("complete", verb="Watched")), WATCHED)

    def test_a_show_under_way_has_a_shelf_of_its_own(self):
        # It used to be filed with the things they had finished. A series is only
        # watched once every announced episode has been seen, so folding the two
        # together put almost every series still coming out among the finished.
        self.assertEqual(note_action(show_entry("progress", verb="Watching")), WATCHING)

    def test_a_show_that_was_dropped_sits_on_neither_shelf(self):
        self.assertEqual(note_action(show_entry("dropped", verb="Dropped")), NOTE)

    def test_an_entry_whose_standing_says_nothing_we_know_is_only_a_note(self):
        self.assertEqual(note_action(show_entry("abandoned", verb="Gave up on")), NOTE)

    def test_the_sentence_no_longer_decides_what_a_tv_entry_records(self):
        # "Want to watch …" holds neither of the words a film's note is read
        # for, which is how every wished-for show came to be filed as neither.
        self.assertEqual(note_action(show_entry("wishlist", verb="Want to watch")), WATCHLIST)

    def test_a_film_is_still_read_the_way_it_always_was(self):
        obj = {
            "id": "https://peer.example/notes/2",
            "type": "Note",
            "content": "Watched Gladiator (2000).",
            "movie": {"tmdb_id": 98},
        }

        self.assertEqual(note_action(obj), WATCHED)


class EpisodeEntryTests(SimpleTestCase):
    """What a shelf holds is the series, not the half-hour of it watched."""

    def test_an_episode_of_a_run_still_going_files_the_series_under_way(self):
        # It used to land among the things they had finished. An episode's own
        # standing is "complete" by the fact of the note existing, and that was
        # the whole of what this read — so every peer who had seen one episode
        # of a series had that series filed as watched.
        self.assertEqual(note_action(episode("progress")), WATCHING)

    def test_an_episode_of_a_series_they_gave_up_on_sits_on_neither_shelf(self):
        self.assertEqual(note_action(episode("dropped")), NOTE)

    def test_the_episode_that_finished_a_series_is_a_viewing(self):
        self.assertEqual(note_action(episode("complete")), WATCHED)

    def test_a_note_that_says_nothing_of_the_series_answers_for_the_episode(self):
        # Every server that is not one of ours, and every note of ours written
        # before the field existed: the episode's own standing is all there is.
        self.assertEqual(note_action(episode("")), WATCHED)

    def test_a_standing_this_server_does_not_know_is_ignored(self):
        # Remote data, read as remote data — and the fallback is the same one a
        # note carrying no standing at all gets.
        self.assertEqual(note_action(episode("halfway")), WATCHED)


class StoredEntryTests(TestCase):
    """The column that caches the rule is filled by the rule."""

    @classmethod
    def setUpTestData(cls):
        cls.remote_actor = FediRemoteActor.objects.create(
            id="https://peer.example/actors/bob",
            username="bob",
            host="peer.example",
            is_moviebuff=True,
        )

    def stored(self, state):
        row = FediRemoteActivity.objects.create(
            remote_actor=self.remote_actor,
            ap_id=f"https://peer.example/act/{state}",
            type="Create",
            payload={"type": "Create", "object": show_entry(state, verb="Want to watch")},
        )
        return row.action

    def test_a_wished_for_show_is_stored_as_a_watchlist_entry(self):
        self.assertEqual(self.stored("wishlist"), WATCHLIST)

    def test_a_watched_show_is_stored_as_a_viewing(self):
        self.assertEqual(self.stored("complete"), WATCHED)
