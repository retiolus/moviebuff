"""What MovieBuff's own plugin sends, held against what this server reads of it.

The address is anonymous: foreign posts must not raise on the member's panel.
"""

import datetime
import json

from django.test import SimpleTestCase

from connectors.plugin_payload import (
    EPISODE_ITEM,
    LIKE,
    MARK_PLAYED,
    MARK_UNPLAYED,
    MOVIE_ITEM,
    RATE,
    SCROBBLE,
    VERSION,
    read,
)

MEMBER = "3f2a1c9d4b5e6f708192a3b4c5d6e7f8"

SHOW = {
    "type": "Series",
    "name": "Twin Peaks",
    "year": 1990,
    "provider_ids": {"Tmdb": "1920", "Imdb": "tt0098936"},
}


def an_event(**named):
    body = {
        "version": VERSION,
        "event": "watched",
        "user_id": MEMBER,
        "item": {
            "type": "Movie",
            "name": "Fire Walk with Me",
            "year": 1992,
            "provider_ids": {"Tmdb": "4520"},
        },
        "state": {"played": True, "favourite": False, "rating": None, "played_at": None},
    }
    body.update(named)
    return json.dumps(body).encode()


class WhatArrivesTests(SimpleTestCase):
    def test_a_film_played_is_a_viewing(self):
        watch = read(an_event())

        self.assertEqual(watch.event, SCROBBLE)
        self.assertEqual(watch.item_kind, MOVIE_ITEM)
        self.assertEqual(watch.title, "Fire Walk with Me")
        self.assertEqual(watch.year, 1992)
        self.assertTrue(watch.played)

    def test_the_catalogue_numbers_arrive_lowercased(self):
        # Provider-name capitalisation is not a promise: Tmdb against tmdb would match nothing.
        watch = read(an_event())

        self.assertEqual(watch.ids, {"tmdb": "4520"})

    def test_an_episode_carries_its_series_numbers_and_its_place(self):
        # An episode's own numbers are usually absent; the show's resolve it.
        watch = read(
            an_event(
                item={
                    "type": "Episode",
                    "name": "Zen, or the Skill to Catch a Killer",
                    "season": 1,
                    "episode": 3,
                    "provider_ids": {},
                    "series": SHOW,
                }
            )
        )

        self.assertEqual(watch.item_kind, EPISODE_ITEM)
        self.assertEqual(watch.series_ids, {"tmdb": "1920", "imdb": "tt0098936"})
        self.assertEqual(watch.series_title, "Twin Peaks")
        self.assertEqual((watch.season_number, watch.episode_number), (1, 3))

    def test_a_grade_out_of_ten_becomes_one_out_of_five(self):
        watch = read(an_event(event="rated", state={"played": True, "rating": 9}))

        self.assertEqual(watch.event, RATE)
        self.assertEqual(watch.rating, 4.5)

    def test_a_like_or_a_dislike_is_not_a_grade(self):
        for kept_as in (10, 1, "10"):
            watch = read(an_event(event="rated", state={"played": True, "rating": kept_as}))

            self.assertEqual(watch.event, LIKE)

    def test_marking_by_hand_is_a_different_verb_from_playing_through(self):
        # Two switches govern these separately: one verb for both would make one govern the other.
        played = read(an_event(event="watched"))
        ticked = read(an_event(event="marked_watched"))

        self.assertEqual(played.event, SCROBBLE)
        self.assertEqual(ticked.event, MARK_PLAYED)

    def test_unmarking_is_its_own_verb(self):
        watch = read(an_event(event="marked_unwatched", state={"played": False}))

        self.assertEqual(watch.event, MARK_UNPLAYED)
        self.assertIs(watch.played, False)

    def test_a_moment_arrives_as_a_moment(self):
        watch = read(an_event(state={"played": True, "played_at": "2026-08-25T20:30:00.0000000Z"}))

        self.assertIsInstance(watch.played_at, datetime.datetime)
        self.assertEqual(watch.played_at.year, 2026)

    def test_a_moment_past_the_edge_of_the_calendar_is_no_moment(self):
        for stamp in ("0001-01-01T00:30:00+01:00", "9999-12-31T23:30:00-01:00", "soon"):
            with self.subTest(stamp):
                watch = read(an_event(state={"played": True, "played_at": stamp}))

                self.assertIsNone(watch.played_at)

    def test_the_state_says_nothing_rather_than_no_when_it_was_not_sent(self):
        # A field left out and a field set to false differ: flattening turns silence into an
        # unwatching.
        watch = read(an_event(state={}))

        self.assertIsNone(watch.played)
        self.assertIsNone(watch.favourite)


class NamingOneThingTests(SimpleTestCase):
    def test_a_film_is_named_by_a_catalogue_number_not_by_the_server_that_holds_it(self):
        # The media server's own id is one machine's fact: a rebuilt library would rewrite evenings.
        watch = read(an_event())

        self.assertEqual(watch.item_id, "movie:tmdb:4520")

    def test_an_episode_with_no_numbers_of_its_own_is_named_by_its_place_in_the_show(self):
        watch = read(
            an_event(
                item={
                    "type": "Episode",
                    "name": "Episode 3",
                    "season": 1,
                    "episode": 3,
                    "provider_ids": {},
                    "series": SHOW,
                }
            )
        )

        self.assertEqual(watch.item_id, "episode:imdb:tt0098936:1:3")

    def test_something_with_no_numbers_anywhere_still_gets_a_name(self):
        watch = read(
            an_event(item={"type": "Movie", "name": "Home video", "year": 2011, "provider_ids": {}})
        )

        self.assertEqual(watch.item_id, "movie:Home video:2011")


class RefusalTests(SimpleTestCase):
    def test_a_version_this_server_was_not_written_for_is_refused_whole(self):
        # A newer plugin must be told the server cannot read it, not have two thirds acted on.
        self.assertIsNone(read(an_event(version=VERSION + 1)))

    def test_the_plugin_this_replaced_is_no_longer_understood(self):
        # The old payload shape is refused outright, not half-read: the panel must show the
        # misconfiguration.
        theirs = json.dumps({"NotificationType": "Scrobble", "Item": {"Name": "Solaris"}}).encode()

        self.assertIsNone(read(theirs))

    def test_nothing_that_is_not_this_document_raises(self):
        for body in (b"", b"not json", b"[]", b'"a string"', b"null", json.dumps({}).encode()):
            with self.subTest(body=body):
                self.assertIsNone(read(body))

    def test_an_event_this_server_does_not_act_on_arrives_with_no_verb(self):
        # Not a refusal: understood, with no shelf for it. A verb the plugin gains later lands here.
        watch = read(an_event(event="paused"))

        self.assertIsNotNone(watch)
        self.assertEqual(watch.event, "")
        self.assertEqual(watch.title, "Fire Walk with Me")
