"""What a member's media server actually sends, held against what we read of it.

The plugin on the other side is nobody's specification. It hands .NET's own
objects to .NET's own serialiser and posts the result, so the shapes below are
that habit written down: capitalised keys, the verb as a word rather than a
number, guids stripped of their dashes, seven digits after the second, grades
out of ten. Every body here is built the way one arrives rather than the way it
would be pleasant to read, because that difference is the whole of what the
reader does and a fixture written in this server's own words would pin nothing.

The hostile half weighs as much as the rest. A hook address is a URL a member
pastes into a box on a machine this server does not own, and whatever else finds
it — a monitor, another service's webhook, a scanner — posts to it too. A reader
that raises on one of those turns somebody else's mistake into an error here, so
what is pinned is that nothing raises and that a body which is not this plugin's
speech comes back as nothing at all.
"""

import datetime
import json

from django.test import SimpleTestCase

from connectors.jellyfin_payload import (
    EPISODE_ITEM,
    MARK_PLAYED,
    MARK_UNPLAYED,
    MOVIE_ITEM,
    PLAY,
    RATE,
    SCROBBLE,
    normalise_id,
    read,
)

# A member's account on the other side, as the plugin writes every guid: thirty-two
# hex characters with not a dash between them.
MEMBER = {"Id": "3f2a1c9d4b5e6f708192a3b4c5d6e7f8", "Name": "casey"}

SESSION = {"Id": "c1d2e3f405162738495a6b7c8d9e0f10", "DeviceName": "Living room"}

SERVER = {"Id": "7788990011223344556677889900aabb", "Name": "basement", "Version": "10.10.3"}

# The whole show travels beside an episode, which is the only place its own
# catalogue numbers appear.
SERIES = {
    "Id": "0f1e2d3c4b5a69788796a5b4c3d2e1f0",
    "Name": "Breaking Bad",
    "Type": "Series",
    "ProductionYear": 2008,
    "ProviderIds": {"Tmdb": "1396", "Imdb": "tt0903747", "Tvdb": "81189"},
}


def user_data(**changes) -> dict:
    """What the server records about this member and this item."""
    state = {
        "Played": False,
        "IsFavorite": False,
        "Rating": None,
        "PlayCount": 0,
        "PlaybackPositionTicks": 0,
        "LastPlayedDate": None,
    }
    state.update(changes)
    return state


def movie(**changes) -> dict:
    """One film, keyed the way the plugin keys it.

    The two catalogues are capitalised differently on purpose: Jellyfin writes
    ``Tmdb``, and whichever scanner filled the row in is free to have written
    something else again.
    """
    return {
        "Id": "9a8b7c6d5e4f30211223344556677889",
        "Name": "The Matrix",
        "Type": "Movie",
        "ProductionYear": 1999,
        "RunTimeTicks": 81720000000,
        "ProviderIds": {"Tmdb": "603", "IMDB": "tt0133093"},
        "UserData": user_data(**changes),
    }


def episode(**changes) -> dict:
    """One episode, which names its season as its parent's number."""
    return {
        "Id": "a1b2c3d4e5f60718293a4b5c6d7e8f90",
        "Name": "Ozymandias",
        "Type": "Episode",
        "ProductionYear": 2013,
        "SeriesName": "Breaking Bad",
        "IndexNumber": 14,
        "ParentIndexNumber": 5,
        "RunTimeTicks": 28380000000,
        "ProviderIds": {"Tmdb": "62161"},
        "UserData": user_data(**changes),
    }


def hook(event, item, *, series=None, session=SESSION, user=MEMBER) -> bytes:
    """One webhook body, in the plugin's own spelling."""
    body = {
        "Event": event,
        "Item": item,
        "User": user,
        "Session": session,
        "Server": SERVER,
        "AdditionalData": None,
    }
    if series is not None:
        body["Series"] = series
    return json.dumps(body).encode()


class ScrobbleTests(SimpleTestCase):
    """The one event that means a member watched something."""

    def test_a_film_that_passed_nine_tenths_arrives_watched(self):
        watch = read(hook("Scrobble", movie(Played=True, PlayCount=1)))

        self.assertEqual(watch.event, SCROBBLE)
        self.assertEqual(watch.item_kind, MOVIE_ITEM)
        self.assertTrue(watch.is_movie)
        self.assertEqual(watch.title, "The Matrix")
        self.assertEqual(watch.year, 1999)
        self.assertIs(watch.played, True)
        self.assertEqual(watch.item_id, "9a8b7c6d5e4f30211223344556677889")

    def test_the_catalogue_numbers_are_spelled_the_way_this_server_spells_them(self):
        # Which catalogue a number belongs to is decided by a key nobody agrees
        # on the capitalisation of, so the agreement is made here.
        self.assertEqual(read(hook("Scrobble", movie())).ids, {"tmdb": "603", "imdb": "tt0133093"})

    def test_an_episode_is_placed_by_the_show_travelling_beside_it(self):
        watch = read(hook("Scrobble", episode(Played=True), series=SERIES))

        self.assertEqual(watch.item_kind, EPISODE_ITEM)
        self.assertEqual(watch.series_title, "Breaking Bad")
        self.assertEqual(watch.series_ids, {"tmdb": "1396", "imdb": "tt0903747", "tvdb": "81189"})
        self.assertEqual((watch.season_number, watch.episode_number), (5, 14))
        self.assertFalse(watch.is_movie)

    def test_an_episodes_own_numbers_are_not_mistaken_for_the_shows(self):
        # Almost nothing outside a media server can resolve the number of a
        # single episode, and none of those numbers names the show.
        watch = read(hook("Scrobble", episode(Played=True), series=SERIES))

        self.assertEqual(watch.ids, {"tmdb": "62161"})

    def test_a_film_belongs_to_no_show_and_to_no_season(self):
        watch = read(hook("Scrobble", movie(Played=True)))

        self.assertEqual(watch.series_ids, {})
        self.assertIsNone(watch.season_number)
        self.assertIsNone(watch.episode_number)


class MarkTests(SimpleTestCase):
    """A member saying so by hand, which arrives outside any playback session."""

    def test_marking_something_played_arrives_with_no_session_at_all(self):
        watch = read(hook("MarkPlayed", movie(Played=True, PlayCount=1), session=None))

        self.assertEqual(watch.event, MARK_PLAYED)
        self.assertIs(watch.played, True)

    def test_unmarking_something_says_not_watched_rather_than_saying_nothing(self):
        watch = read(hook("MarkUnplayed", movie(Played=False), session=None))

        self.assertEqual(watch.event, MARK_UNPLAYED)
        self.assertIs(watch.played, False)

    def test_an_item_carrying_no_user_data_leaves_both_flags_unsaid(self):
        # Nothing said is not the same answer as no: reading the first as the
        # second would turn a pause on a film into an unwatching of it.
        bare = {"Id": "9a8b7c6d5e4f30211223344556677889", "Name": "The Matrix", "Type": "Movie"}
        watch = read(hook("Play", bare))

        self.assertIsNone(watch.played)
        self.assertIsNone(watch.favourite)

    def test_a_starred_film_is_read_as_starred(self):
        # Worth reading even though no live event ever carries it: the same
        # reader is handed rows a backfill fetched, where a star is all there is.
        self.assertIs(read(hook("MarkPlayed", movie(IsFavorite=True))).favourite, True)


class RateTests(SimpleTestCase):
    """Grades, which arrive on a scale this project does not use."""

    def test_a_grade_out_of_ten_arrives_out_of_five(self):
        watch = read(hook("Rate", movie(Rating=9.0), session=None))

        self.assertEqual(watch.event, RATE)
        self.assertEqual(watch.rating, 4.5)

    def test_no_grade_at_all_reads_as_no_grade(self):
        self.assertIsNone(read(hook("Rate", movie())).rating)
        # Zero is where a member's grade stops being one; this scale starts above it.
        self.assertIsNone(read(hook("Rate", movie(Rating=0.0))).rating)

    def test_a_grade_past_the_top_of_the_scale_is_held_at_the_top(self):
        # A grade too high is still a member saying they loved it.
        self.assertEqual(read(hook("Rate", movie(Rating=11.0))).rating, 5.0)


class PairingTests(SimpleTestCase):
    """Which account on the other side sent this, which is a comparison of strings."""

    def test_one_account_lands_on_one_spelling_however_it_was_written(self):
        # The webhook writes the guid bare and the REST API writes it cut by
        # dashes. A connection paired from one has to match an event from the
        # other, and nothing but this makes the two comparable.
        bare = read(hook("Scrobble", movie(), user={"Id": MEMBER["Id"].upper(), "Name": "casey"}))
        dashed = read(
            hook(
                "Scrobble",
                movie(),
                user={"Id": "3f2a1c9d-4b5e-6f70-8192-a3b4c5d6e7f8", "Name": "casey"},
            )
        )

        self.assertEqual(bare.remote_user_id, dashed.remote_user_id)
        self.assertEqual(bare.remote_user_id, "3f2a1c9d4b5e6f708192a3b4c5d6e7f8")

    def test_the_member_is_named_as_well_as_numbered(self):
        self.assertEqual(read(hook("Scrobble", movie())).remote_user_name, "casey")

    def test_a_payload_naming_nobody_pairs_with_nobody(self):
        watch = read(hook("Scrobble", movie(), user=None))

        self.assertEqual(watch.remote_user_id, "")
        self.assertEqual(watch.remote_user_name, "")

    def test_nothing_at_all_normalises_to_the_empty_string(self):
        self.assertEqual(normalise_id(None), "")
        self.assertEqual(normalise_id("  AB-CD  "), "abcd")


class MomentTests(SimpleTestCase):
    """When it was watched, which .NET writes with a precision Python has no room for."""

    def test_seven_digits_after_the_second_and_a_trailing_z_read_as_an_instant(self):
        watch = read(
            hook("Scrobble", movie(Played=True, LastPlayedDate="2026-08-21T20:14:07.1234567Z"))
        )

        self.assertEqual(
            watch.played_at, datetime.datetime(2026, 8, 21, 20, 14, 7, 123456, tzinfo=datetime.UTC)
        )
        self.assertIsNotNone(watch.played_at.tzinfo)

    def test_a_stamp_in_another_zone_is_brought_back_to_utc(self):
        # A media server in the member's own timezone is the normal case, and a
        # viewing filed a day out is what happens if that offset is ignored.
        watch = read(hook("Scrobble", movie(LastPlayedDate="2026-08-21T22:14:07.0000000+02:00")))

        self.assertEqual(
            watch.played_at, datetime.datetime(2026, 8, 21, 20, 14, 7, tzinfo=datetime.UTC)
        )

    def test_a_stamp_with_no_zone_at_all_is_read_as_utc(self):
        watch = read(hook("Scrobble", movie(LastPlayedDate="2026-08-21T20:14:07")))

        self.assertEqual(
            watch.played_at, datetime.datetime(2026, 8, 21, 20, 14, 7, tzinfo=datetime.UTC)
        )

    def test_nothing_played_yet_is_no_instant(self):
        self.assertIsNone(read(hook("Play", movie())).played_at)
        self.assertIsNone(read(hook("Play", movie(LastPlayedDate="the other day"))).played_at)


class HostileBodyTests(SimpleTestCase):
    """What arrives at a hook address that is not this plugin talking."""

    def test_a_body_that_is_not_this_plugins_speech_reads_as_nothing(self):
        bodies = [
            b"",
            b"null",
            b"[]",
            b'{"Item": {"Type": "Movie"}}',
            b"\xff\xfe not json at all",
            b"<html><body>hello</body></html>",
            # A document that is legal JSON right up to the point where reading
            # it exhausts the stack.
            b"[" * 20000,
        ]

        for body in bodies:
            with self.subTest(body=body[:24]):
                self.assertIsNone(read(body))

    def test_a_body_reads_the_same_as_text_as_it_does_as_bytes(self):
        self.assertEqual(read(hook("Scrobble", movie())), read(hook("Scrobble", movie()).decode()))

    def test_an_event_with_no_item_is_still_an_event_that_arrived(self):
        watch = read(hook("Play", None))

        self.assertIsNotNone(watch)
        self.assertEqual(watch.event, PLAY)
        self.assertEqual(watch.item_kind, "")
        self.assertEqual(watch.title, "")
        self.assertEqual(watch.ids, {})
        # Whose event it was survives an item that did not.
        self.assertEqual(watch.remote_user_id, MEMBER["Id"])

    def test_a_verb_this_server_never_heard_of_is_reported_rather_than_refused(self):
        # The plugin gains verbs between releases and this catalogue learns them
        # later. A member is owed a line saying what came and why nothing
        # followed, which needs the event kept rather than dropped.
        watch = read(hook("SessionStarted", movie(Played=True)))

        self.assertIsNotNone(watch)
        self.assertEqual(watch.event, "")
        self.assertEqual(watch.item_kind, MOVIE_ITEM)
        self.assertIs(watch.played, True)

    def test_an_item_this_catalogue_has_no_shelf_for_is_reported_too(self):
        watch = read(hook("Scrobble", {"Id": "1234567890abcdef1234567890abcdef", "Type": "Audio"}))

        self.assertEqual(watch.event, SCROBBLE)
        self.assertEqual(watch.item_kind, "")
