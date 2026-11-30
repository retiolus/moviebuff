"""What Plex Media Server posts, held against what this server reads of it.

Payloads cut down from a real Plex Media Server's (1.43.5.11079, 2026-11-11), the account removed.
"""

import json

from django.test import SimpleTestCase

from connectors.plex_webhook import document, holder_name, payload_of, worth_keeping
from connectors.plugin_payload import EPISODE_ITEM, MOVIE_ITEM, RATE, SCROBBLE, read

HOLDER = "890187893"


def a_webhook(event="media.scrobble", *, user=True, metadata=None, **extra):
    """One webhook as Plex Media Server posts it, in its ``payload`` part."""
    return {
        "event": event,
        "user": user,
        "owner": True,
        "Account": {"id": int(HOLDER), "thumb": "https://plex.tv/u/x", "title": "Reader"},
        "Server": {"title": "plex-test", "uuid": "572ea2cfd4c1a88b254ff4586a8ba99a40a80cfc"},
        "Player": {"local": True, "publicAddress": "203.0.113.4", "title": "Plex Web", "uuid": "p"},
        "Metadata": metadata or a_film(),
        **extra,
    }


def a_film(**changed):
    film = {
        "librarySectionType": "movie",
        "ratingKey": "44",
        "key": "/library/metadata/44",
        "guid": "plex://movie/5d776824e6d55c002040ae65",
        "type": "movie",
        "title": "8 Mile",
        "rating": 7.5,
        "audienceRating": 5.4,
        "viewCount": 1,
        "lastViewedAt": 1794413812,
        "year": 2002,
        "Guid": [{"id": "imdb://tt0298203"}, {"id": "tmdb://65"}, {"id": "tvdb://1366"}],
    }
    film.update(changed)
    return film


def an_episode(**changed):
    episode = {
        "librarySectionType": "show",
        "ratingKey": "1936545",
        "type": "episode",
        "title": "Winter Is Coming",
        "grandparentTitle": "Game of Thrones",
        "parentTitle": "Season 1",
        "guid": "plex://episode/5d9c1275e98e47001eb84029",
        "parentGuid": "plex://season/602e67d31d3358002c411c39",
        "grandparentGuid": "plex://show/5d9c086c46115600200aa2fe",
        "index": 1,
        "parentIndex": 1,
        "year": 2011,
        "Guid": [{"id": "imdb://tt1480055"}, {"id": "tmdb://63056"}, {"id": "tvdb://3254641"}],
    }
    episode.update(changed)
    return episode


def said(webhook):
    """Read a kept webhook the way the rest of the hook's road reads it."""
    return read(json.dumps(document(webhook, holder_id=HOLDER, holder_name="Reader")))


class WhatIsKeptTests(SimpleTestCase):
    def test_the_holder_finishing_something_is_kept(self):
        self.assertTrue(worth_keeping(a_webhook()))
        self.assertTrue(worth_keeping(a_webhook("media.rate", rating=7.0)))

    def test_somebody_else_on_the_holders_own_server_is_not(self):
        # The owner's webhook hears everybody who watches on their server; only
        # ``user`` says the holder is the one who did.
        self.assertFalse(worth_keeping(a_webhook(user=False)))

    def test_a_play_started_paused_or_stopped_is_not(self):
        for event in ("media.play", "media.pause", "media.resume", "media.stop", "library.new"):
            with self.subTest(event=event):
                self.assertFalse(worth_keeping(a_webhook(event)))

    def test_the_payload_part_is_read_and_anything_else_is_nothing(self):
        self.assertEqual(payload_of(json.dumps({"event": "x"}))["event"], "x")
        for raw in (None, "", "not json", "[1, 2]", b"\xff\xfe", "[" * 100_000):
            with self.subTest(raw=raw):
                self.assertIsNone(payload_of(raw))

    def test_the_holder_is_named_as_plex_names_the_account(self):
        self.assertEqual(holder_name(a_webhook()), "Reader")
        self.assertEqual(holder_name({"Account": {"title": 3}}), "")


class WhatItSaysTests(SimpleTestCase):
    def test_a_film_scrobbled_is_a_viewing_of_that_film(self):
        watch = said(a_webhook())

        self.assertEqual(watch.event, SCROBBLE)
        self.assertEqual(watch.item_kind, MOVIE_ITEM)
        self.assertEqual((watch.title, watch.year), ("8 Mile", 2002))
        self.assertEqual(
            watch.ids,
            {"imdb": "tt0298203", "tmdb": "65", "tvdb": "1366", "plex": "5d776824e6d55c002040ae65"},
        )
        self.assertEqual(watch.remote_user_id, HOLDER)
        self.assertTrue(watch.played)

    def test_a_finished_play_carries_no_grade_however_the_item_was_rated(self):
        # A grade comes with media.rate, under its own switch, or not at all.
        self.assertIsNone(said(a_webhook(metadata=a_film(userRating=9.0))).rating)

    def test_the_critics_rating_on_the_item_is_not_the_members(self):
        # ``Metadata.rating`` is the critics' score Plex shows on the page.
        self.assertIsNone(said(a_webhook()).rating)

    def test_a_rating_is_out_of_ten_there_and_out_of_five_here(self):
        watch = said(a_webhook("media.rate", rating=7.0, metadata=a_film(userRating=7.0)))

        self.assertEqual(watch.event, RATE)
        self.assertEqual(watch.rating, 3.5)

    def test_a_rating_taken_off_is_no_rating(self):
        # What Plex sends when the stars are cleared: -1, and no userRating.
        self.assertIsNone(said(a_webhook("media.rate", rating=-1.0)).rating)

    def test_an_episode_carries_its_place_and_its_series_by_plexs_number(self):
        watch = said(a_webhook(metadata=an_episode()))

        self.assertEqual(watch.item_kind, EPISODE_ITEM)
        self.assertEqual((watch.season_number, watch.episode_number), (1, 1))
        self.assertEqual(watch.series_title, "Game of Thrones")
        # Only Plex's own number for the series: the rest is asked of its catalogue.
        self.assertEqual(watch.series_ids, {"plex": "5d9c086c46115600200aa2fe"})
        self.assertEqual(watch.ids["tvdb"], "3254641")

    def test_an_older_agents_episode_names_its_series_in_its_guid(self):
        watch = said(
            a_webhook(
                metadata=an_episode(
                    guid="com.plexapp.agents.thetvdb://121361/1/1?lang=en",
                    grandparentGuid="com.plexapp.agents.thetvdb://121361?lang=en",
                    Guid=None,
                )
            )
        )

        # The number in an episode's guid is its series', never the episode's own.
        self.assertEqual(watch.series_ids, {"tvdb": "121361"})
        self.assertEqual(watch.ids, {})

    def test_an_older_agents_film_is_named_by_its_guid(self):
        for guid, ids in (
            ("com.plexapp.agents.imdb://tt0298203?lang=en", {"imdb": "tt0298203"}),
            ("com.plexapp.agents.themoviedb://65?lang=en", {"tmdb": "65"}),
            ("local://4", {}),
        ):
            with self.subTest(guid=guid):
                self.assertEqual(said(a_webhook(metadata=a_film(guid=guid, Guid=None))).ids, ids)

    def test_a_number_that_is_not_one_is_left_out(self):
        film = a_film(Guid=[{"id": "tmdb://65/../x"}, {"id": "tmdb://"}, {"id": 3}, "x"])

        self.assertEqual(said(a_webhook(metadata=film)).ids, {"plex": "5d776824e6d55c002040ae65"})

    def test_a_kind_this_catalogue_has_no_shelf_for_says_so(self):
        watch = said(a_webhook(metadata={"type": "track", "title": "Lose Yourself"}))

        self.assertEqual(watch.item_kind, "")
