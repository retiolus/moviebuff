"""What a TV mark records, read from the mark and not from its sentence."""

from django.test import TestCase

from fedi.cards import NOTE, note_action
from fedi.models import FediRemoteActivity, FediRemoteActor
from fedi.services.movies import WATCHED, WATCHING, WATCHLIST

SHOW_TAG = {
    "type": "TVShow",
    "href": "https://peer.example/tv/1",
    "name": "Severance",
}


def mark(state, *, verb):
    """Return the Note a peer publishes for a show it has put on a shelf."""
    return {
        "id": "https://peer.example/notes/1",
        "type": "Note",
        "content": f'{verb} <a href="https://peer.example/tv/1">Severance</a>.',
        "tv": {"type": "show", "tmdb_id": 95396},
        "tag": [SHOW_TAG],
        "watchState": state,
    }


class TvNoteActionTests(TestCase):
    def test_a_show_meant_to_be_watched_is_a_watchlist_entry(self):
        self.assertEqual(note_action(mark("wishlist", verb="Want to watch")), WATCHLIST)

    def test_a_show_watched_through_is_a_viewing(self):
        self.assertEqual(note_action(mark("complete", verb="Watched")), WATCHED)

    def test_a_show_under_way_has_a_shelf_of_its_own(self):
        # It used to be filed with the things they had finished. A series is only
        # watched once every announced episode has been seen, so folding the two
        # together put almost every series still coming out among the finished.
        self.assertEqual(note_action(mark("progress", verb="Watching")), WATCHING)

    def test_a_show_that_was_dropped_sits_on_neither_shelf(self):
        self.assertEqual(note_action(mark("dropped", verb="Dropped")), NOTE)

    def test_a_mark_whose_standing_says_nothing_we_know_is_only_a_note(self):
        self.assertEqual(note_action(mark("abandoned", verb="Gave up on")), NOTE)

    def test_the_sentence_no_longer_decides_what_a_tv_mark_records(self):
        # "Want to watch …" holds neither of the words a film's note is read
        # for, which is how every wished-for show came to be filed as neither.
        self.assertEqual(note_action(mark("wishlist", verb="Want to watch")), WATCHLIST)

    def test_a_film_is_still_read_the_way_it_always_was(self):
        obj = {
            "id": "https://peer.example/notes/2",
            "type": "Note",
            "content": "Watched Gladiator (2000).",
            "movie": {"tmdb_id": 98},
        }

        self.assertEqual(note_action(obj), WATCHED)


class StoredMarkTests(TestCase):
    """The column that caches the rule is filled by the rule."""

    def setUp(self):
        self.remote_actor = FediRemoteActor.objects.create(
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
            payload={"type": "Create", "object": mark(state, verb="Want to watch")},
        )
        return row.action

    def test_a_wished_for_show_is_stored_as_a_watchlist_entry(self):
        self.assertEqual(self.stored("wishlist"), WATCHLIST)

    def test_a_watched_show_is_stored_as_a_viewing(self):
        self.assertEqual(self.stored("complete"), WATCHED)
