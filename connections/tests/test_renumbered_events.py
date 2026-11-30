"""An event numbered the media server's way, on a series TMDB numbers its own."""

from unittest.mock import patch

from django.core.cache import cache

from connections import ingest
from connections.models import InboxEvent
from connections.tests.test_ingest import IngestTestCase, an_episode, an_event
from tv.models import TvEpisode, TvShow, TvWatch
from tv.services.catalogue import TmdbUnreachable
from tv.tests.test_numbering import APOTHECARY_COURS, APOTHECARY_SEASONS, FakeTmdb

THE_SERIES = {
    "type": "Series",
    "name": "The Apothecary Diaries",
    "provider_ids": {"Tmdb": "220542", "Tvdb": "431162", "Imdb": "tt26743760"},
}


def s03e05(kind="watched"):
    return an_event(kind, an_episode(season=3, number=5, title="ToonsHub"), series=THE_SERIES)


class RenumberedEventTests(IngestTestCase):
    def setUp(self):
        super().setUp()
        cache.clear()
        self.show = TvShow.objects.create(
            tmdb_id=220542, title="The Apothecary Diaries", translations={}
        )
        self.tmdb = FakeTmdb({1: 60}, [APOTHECARY_SEASONS, APOTHECARY_COURS])
        patcher = patch("tv.services.catalogue.TMDbConnector", return_value=self.tmdb)
        patcher.start()
        self.addCleanup(patcher.stop)

    def arrive(self, body):
        event = InboxEvent.objects.create(connection=self.connection, body=body)
        return ingest.process(event)

    def test_a_season_tmdb_does_not_have_lands_on_the_episode_it_means(self):
        event = self.arrive(s03e05())

        self.assertEqual(event.status, InboxEvent.PROCESSED)
        self.assertEqual(
            TvWatch.objects.get().episode,
            TvEpisode.objects.get(season__show=self.show, episode_number=53),
        )

    def test_the_same_event_twice_is_one_viewing(self):
        self.arrive(s03e05())
        self.arrive(s03e05())

        self.assertEqual(TvWatch.objects.count(), 1)

    def test_taking_it_back_finds_the_episode_the_log_landed_on(self):
        self.arrive(s03e05("marked_watched"))

        event = self.arrive(s03e05("marked_unwatched"))

        self.assertEqual(event.status, InboxEvent.PROCESSED)
        self.assertFalse(TvWatch.objects.exists())

    def test_tmdb_being_down_leaves_the_event_unsettled_for_a_retry(self):
        # Settled as unresolved it would never be looked at again, for a viewing
        # that has a perfectly good place to land the moment TMDB answers.
        self.tmdb.listing_down = True
        event = InboxEvent.objects.create(connection=self.connection, body=s03e05())

        with self.assertRaises(TmdbUnreachable):
            ingest.process(event)

        event.refresh_from_db()
        self.assertEqual(event.status, InboxEvent.RECEIVED)
        self.assertFalse(TvWatch.objects.exists())

        self.tmdb.listing_down = False
        self.assertEqual(ingest.process(event).status, InboxEvent.PROCESSED)

    def test_a_series_with_nothing_to_cross_it_stays_unresolved(self):
        self.tmdb.groups = [APOTHECARY_COURS]

        event = self.arrive(s03e05())

        self.assertEqual(event.status, InboxEvent.UNRESOLVED)
        self.assertFalse(TvWatch.objects.exists())
