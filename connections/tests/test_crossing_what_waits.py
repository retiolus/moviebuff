"""What a waiting episode is suggested, once TMDB has said where it belongs."""

from unittest.mock import patch

from django.core.cache import cache
from django.test import override_settings
from django.utils import timezone

from connections import preparing, tasks, unplaced
from connections.models import InboxEvent, TitleLink
from connections.tests.test_ingest import IngestTestCase, a_film, an_episode, an_event
from connectors.plugin_payload import read as read_payload
from fedi.models import FediActivity
from tv.models import TMDB_SEASONS, TvEpisode, TvSeason, TvShow, TvSourceNumbering, TvWatch
from tv.tests.test_numbering import APOTHECARY_COURS, APOTHECARY_SEASONS, FakeTmdb, episode_id

THE_SERIES = {
    "type": "Series",
    "name": "The Apothecary Diaries",
    "provider_ids": {"Tmdb": "220542"},
}


def episode(season, number, kind="watched"):
    return an_event(kind, an_episode(season=season, number=number, title="x"), series=THE_SERIES)


class WaitingEpisodesCase(IngestTestCase):
    """The Apothecary Diaries as TMDB files it, watched by hand as far as E51."""

    def setUp(self):
        super().setUp()
        cache.clear()
        self.show = TvShow.objects.create(
            tmdb_id=220542, title="The Apothecary Diaries", translations={}
        )
        self.season = TvSeason.objects.create(
            show=self.show, season_number=1, episode_count=60, translations={}
        )
        self.episodes = {
            number: TvEpisode.objects.create(
                season=self.season,
                episode_number=number,
                tmdb_episode_id=episode_id(1, number),
                air_date="2026-01-01",
            )
            for number in range(1, 61)
        }
        for number in (49, 50, 51):
            TvWatch.objects.create(
                user=self.user, episode=self.episodes[number], watched_date=timezone.now()
            )
        self.tmdb = FakeTmdb({1: 60}, [APOTHECARY_SEASONS, APOTHECARY_COURS])
        patcher = patch("tv.services.catalogue.TMDbConnector", return_value=self.tmdb)
        patcher.start()
        self.addCleanup(patcher.stop)

    def stranded(self, body):
        return InboxEvent.objects.create(
            connection=self.connection, body=body, status=InboxEvent.UNRESOLVED, summary="Stranded"
        )

    def proposals(self):
        group = unplaced.read_unplaced(self.connection).groups[0]
        return [item.proposal.episode_number if item.proposal else None for item in group.items]

    def remember(self, season, number, on):
        TvSourceNumbering.objects.create(
            episode=self.episodes[on],
            ordering_scheme=TMDB_SEASONS,
            season_number=season,
            episode_number=number,
        )


class CrossWhatWaitsTests(WaitingEpisodesCase):
    def test_every_waiting_episode_is_then_suggested_where_it_belongs(self):
        # Counting from the last viewing, E51, put S03E01 on E52 and left the rest
        # with nothing, since the count ran past what had aired.
        for number in (1, 3, 4, 5):
            self.stranded(episode(3, number))

        preparing.cross_what_waits(self.connection)

        self.assertEqual(self.proposals(), [49, 51, 52, 53])

    def test_looking_up_writes_no_viewing_and_tells_nobody(self):
        self.stranded(episode(3, 5))
        activities = FediActivity.objects.count()

        with self.captureOnCommitCallbacks(execute=True):
            preparing.cross_what_waits(self.connection)

        self.assertEqual(TvWatch.objects.count(), 3)
        self.assertEqual(FediActivity.objects.count(), activities)
        event = InboxEvent.objects.get()
        self.assertEqual(event.status, InboxEvent.UNRESOLVED)

    def test_tmdb_being_down_changes_nothing_and_raises_nothing(self):
        self.stranded(episode(3, 5))
        self.tmdb.listing_down = True

        with self.assertLogs("connections.tasks", "WARNING"):
            tasks.cross_waiting(self.connection.pk)

        self.assertFalse(TvSourceNumbering.objects.exists())

    def test_a_series_nobody_knows_does_not_use_up_the_pass(self):
        strangers = {"type": "Series", "name": "Unknown", "provider_ids": {"Tmdb": "99"}}
        for number in range(1, 4):
            body = an_event("watched", an_episode(season=1, number=number), series=strangers)
            self.stranded(body)
        self.stranded(episode(3, 5))

        with patch("connections.preparing.CROSSED_AT_ONCE", 2):
            preparing.cross_what_waits(self.connection)

        self.assertEqual(TvSourceNumbering.objects.count(), 1)

    def test_an_episode_taken_back_since_is_not_looked_up(self):
        self.stranded(episode(3, 5))
        self.stranded(episode(3, 5, kind="marked_unwatched"))

        preparing.cross_what_waits(self.connection)

        self.assertEqual(self.tmdb.listings, 0)

    def test_a_film_is_not_looked_up(self):
        self.stranded(an_event("watched", a_film(tmdb=None, title="A Film")))

        preparing.cross_what_waits(self.connection)

        self.assertEqual(self.tmdb.listings, 0)

    def test_one_pass_is_bounded(self):
        for number in range(1, 25):
            self.stranded(episode(2, number))

        with patch("connections.preparing.CROSSED_AT_ONCE", 2):
            preparing.cross_what_waits(self.connection)

        self.assertEqual(TvSourceNumbering.objects.count(), 2)


class SuggestionOrderTests(WaitingEpisodesCase):
    def test_a_known_crossing_outranks_counting_from_the_last_viewing(self):
        self.remember(3, 4, on=52)
        self.stranded(episode(3, 4))

        self.assertEqual(self.proposals(), [52])

    def test_an_episode_next_to_a_known_crossing_is_counted_from_it(self):
        self.remember(3, 4, on=52)
        self.stranded(episode(3, 1))

        self.assertEqual(self.proposals(), [49])

    def test_what_the_member_linked_outranks_a_crossing(self):
        self.remember(3, 4, on=52)
        TitleLink.objects.create(
            connection=self.connection,
            key="anything",
            series_key=unplaced.series_key(read_payload(episode(3, 4))),
            season_number=3,
            episode_number=4,
            episode=self.episodes[20],
        )
        self.stranded(episode(3, 4))

        self.assertEqual(self.proposals(), [20])

    def test_numbers_tmdb_holds_as_they_stand_outrank_counting(self):
        # What a live event would land on, had TMDB answered the day it arrived.
        self.stranded(episode(1, 30))

        self.assertEqual(self.proposals(), [30])

    def test_numbers_tmdb_holds_as_they_stand_outrank_a_neighbouring_crossing(self):
        self.remember(1, 40, on=10)
        self.stranded(episode(1, 30))

        self.assertEqual(self.proposals(), [30])

    def test_a_remembered_crossing_outranks_tmdbs_own_number_as_a_live_event_does(self):
        self.remember(1, 30, on=10)
        self.stranded(episode(1, 30))

        self.assertEqual(self.proposals(), [10])

    def test_tmdbs_own_number_not_out_yet_does_not_hide_the_count(self):
        TvEpisode.objects.filter(pk=self.episodes[30].pk).update(air_date="2099-01-01")
        self.stranded(episode(1, 30))

        self.assertEqual(self.proposals(), [52])

    def test_with_nothing_known_it_still_counts_from_the_last_viewing(self):
        self.stranded(episode(3, 1))

        self.assertEqual(self.proposals(), [52])


@override_settings(ROOT_URLCONF="moviebuff.urls")
class QueueCrossingTests(WaitingEpisodesCase):
    def test_it_is_asked_for_once_a_day_however_often_the_panel_is_read(self):
        with patch.object(tasks.cross_waiting, "delay") as delay:
            tasks.queue_crossing(self.connection)
            tasks.queue_crossing(self.connection)

        delay.assert_called_once_with(self.connection.pk)

    def test_a_broker_out_does_not_reach_the_page_and_the_next_look_asks_again(self):
        with (
            patch.object(tasks.cross_waiting, "delay", side_effect=OSError("down")),
            self.assertLogs("connections.tasks", "WARNING"),
        ):
            tasks.queue_crossing(self.connection)

        with patch.object(tasks.cross_waiting, "delay") as delay:
            tasks.queue_crossing(self.connection)
        delay.assert_called_once_with(self.connection.pk)

    def test_a_cache_out_does_not_reach_the_page(self):
        with (
            patch("connections.tasks.cache.add", side_effect=OSError("down")),
            patch("connections.tasks.cache.delete", side_effect=OSError("down")),
            self.assertLogs("connections.tasks", "WARNING"),
        ):
            tasks.queue_crossing(self.connection)

    def test_tmdb_down_lets_the_next_look_ask_again(self):
        self.stranded(episode(3, 5))
        self.tmdb.listing_down = True
        with self.assertLogs("connections.tasks", "WARNING"):
            tasks.queue_crossing(self.connection)

        with patch.object(tasks.cross_waiting, "delay") as delay:
            tasks.queue_crossing(self.connection)
        delay.assert_called_once_with(self.connection.pk)

    def test_the_task_does_the_looking_up(self):
        self.stranded(episode(3, 5))

        tasks.cross_waiting(self.connection.pk)

        self.assertEqual(self.proposals(), [53])

    def test_a_connection_deleted_since_is_an_answer(self):
        tasks.cross_waiting(self.connection.pk + 1000)
