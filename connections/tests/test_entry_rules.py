"""What a media server sends follows the entry rules a member's own gestures follow."""

import datetime
from unittest.mock import patch

from django.test import override_settings
from django.urls import reverse
from django.utils import timezone

from connections import ingest, links, tasks, unplaced
from connections.models import InboxEvent
from connections.tests.test_ingest import (
    A_SERIES,
    AN_EVENING,
    IngestTestCase,
    a_film,
    a_series,
    an_episode,
    an_event,
)
from fedi.models import FediActivity
from moviebuff.catalogue_search import Found
from moviebuff.shelf_rows import CORRECTION_WINDOW
from moviebuff.viewings import SOURCE_JELLYFIN, Held
from movies.entries import remove_viewing
from movies.models import Watched
from tv.models import TvEpisode, TvSeason, TvShow, TvWatch
from tv.services.removals import remove_viewing as remove_tv_viewing


def tonight(hours=0):
    return (timezone.now() - datetime.timedelta(hours=hours)).isoformat()


def nine_tonight():
    """A "now" hours away from midnight: a play minutes before it is still today's."""
    return datetime.datetime(2026, 8, 25, 21, 0, tzinfo=timezone.get_current_timezone())


def frozen_at(moment):
    return patch("django.utils.timezone.now", return_value=moment)


@override_settings(ACTIVITYPUB_ENABLED=True, ACTIVITYPUB_DOMAIN="https://example.com")
class FilmTests(IngestTestCase):
    def keep(self, event):
        links.keep_held(connection=self.connection, event_pk=event.pk)
        event.refresh_from_db()
        return event

    def test_a_film_not_out_yet_waits_to_be_put_right(self):
        type(self.movie).objects.filter(pk=self.movie.pk).update(
            release_date=timezone.localdate() + datetime.timedelta(days=90)
        )

        with patch("connections.preparing.catalogue_search.find", return_value=Found()):
            event = self.arrive(an_event("watched", a_film()))

        self.assertEqual((event.status, event.held), (InboxEvent.UNRESOLVED, Held.NOT_OUT))
        self.assertFalse(self.viewings().exists())

    def test_a_play_dated_on_a_day_still_to_come_waits(self):
        later = (timezone.now() + datetime.timedelta(days=3)).isoformat()

        event = self.arrive(an_event("watched", a_film(seen=later)))

        self.assertEqual((event.status, event.held), (InboxEvent.UNRESOLVED, Held.TO_COME))
        self.assertFalse(self.viewings().exists())

    def test_a_film_played_today_keeps_the_time_it_was_played(self):
        now = nine_tonight()
        played = now - datetime.timedelta(minutes=5)

        with frozen_at(now):
            self.arrive(an_event("watched", a_film(seen=played.isoformat())))

        self.assertEqual(self.viewings().get().watched_date, played)

    def test_a_film_played_another_day_keeps_the_day_alone(self):
        self.arrive(an_event("watched", a_film(seen=AN_EVENING)))

        entry = self.viewings().get()
        self.assertEqual(timezone.localdate(entry.watched_date), datetime.date(2026, 8, 20))
        self.assertEqual(timezone.localtime(entry.watched_date).hour, 0)

    def test_a_viewing_taken_back_and_sent_again_waits_and_can_be_put_back(self):
        self.arrive(an_event("watched", a_film()))
        remove_viewing(self.viewings().get())

        event = self.arrive(an_event("watched", a_film()))
        self.assertEqual((event.status, event.held), (InboxEvent.UNRESOLVED, Held.TAKEN_BACK))
        self.assertFalse(self.viewings().exists())

        self.assertEqual(self.keep(event).status, InboxEvent.PROCESSED)
        self.assertEqual(self.viewings().count(), 1)

    def test_a_viewing_taken_back_an_hour_ago_and_put_back_takes_its_name_again(self):
        self.arrive(an_event("watched", a_film()))
        entry = self.viewings().get()
        long_ago = timezone.now() - CORRECTION_WINDOW * 2
        Watched.objects.filter(pk=entry.pk).update(created_at=long_ago)
        FediActivity.objects.filter(pk=entry.activity_id).update(created_at=long_ago)
        remove_viewing(Watched.objects.get(pk=entry.pk))

        event = self.keep(self.arrive(an_event("watched", a_film())))

        self.assertEqual(event.status, InboxEvent.PROCESSED)
        self.assertEqual(self.viewings().get().source_ref, entry.source_ref)

    def test_a_rewatch_waits_and_confirmed_says_so_leaving_an_undated_viewing_be(self):
        self.arrive(an_event("watched", a_film()))
        undated = Watched.objects.create(
            user=self.user, movie=self.movie, watched_precision="unknown"
        )

        event = self.arrive(an_event("watched", a_film(seen="2026-09-02T20:00:00Z")))
        self.assertEqual(event.held, Held.REWATCH)

        self.assertEqual(self.keep(event).status, InboxEvent.PROCESSED)
        rewatch = self.viewings().latest("pk")
        self.assertIn("Rewatched", rewatch.activity.payload["object"]["content"])
        self.assertEqual(self.viewings().count(), 3)
        undated.refresh_from_db()
        self.assertIsNone(undated.watched_date)

    def test_an_undated_viewing_takes_the_day_it_was_played(self):
        Watched.objects.create(user=self.user, movie=self.movie, watched_precision="unknown")

        self.arrive(an_event("watched", a_film()))

        self.assertEqual(
            timezone.localdate(self.viewings().get().watched_date), datetime.date(2026, 8, 20)
        )

    def test_a_rating_with_no_viewing_waits_and_kept_logs_an_undated_graded_viewing(self):
        event = self.arrive(an_event("rated", a_film(rating=8)))
        self.assertEqual((event.status, event.held), (InboxEvent.UNRESOLVED, Held.GRADE_ONLY))

        self.keep(event)

        entry = self.viewings().get()
        self.assertEqual((entry.rating, entry.watched_date), (4.0, None))
        self.assertTrue(entry.activity.backfilled)

    def test_a_rating_of_a_film_not_out_yet_waits_to_be_put_right(self):
        type(self.movie).objects.filter(pk=self.movie.pk).update(
            release_date=timezone.localdate() + datetime.timedelta(days=90)
        )

        event = self.arrive(an_event("rated", a_film(rating=8)))

        self.assertEqual(event.held, Held.NOT_OUT)

    def test_a_rating_kept_logs_a_viewing_that_says_it_came_from_the_server(self):
        self.keep(self.arrive(an_event("rated", a_film(rating=8))))

        self.assertEqual(self.viewings().get().source, SOURCE_JELLYFIN)

    def test_what_waits_is_on_the_page_with_its_answer(self):
        self.arrive(an_event("watched", a_film()))
        remove_viewing(self.viewings().get())
        event = self.arrive(an_event("watched", a_film()))
        self.client.force_login(self.user)

        page = self.client.get(reverse("unplaced_list"))

        self.assertContains(page, str(Held.TAKEN_BACK.label))
        self.assertContains(page, reverse("unplaced_keep", args=[self.connection.pk, event.pk]))
        with patch.object(tasks.keep_title, "delay") as queued:
            self.client.post(reverse("unplaced_keep", args=[self.connection.pk, event.pk]))
        queued.assert_called_once_with(self.connection.pk, event.pk)

    def test_only_its_owner_may_answer_for_a_title(self):
        self.arrive(an_event("watched", a_film()))
        remove_viewing(self.viewings().get())
        event = self.arrive(an_event("watched", a_film()))
        stranger = type(self.user).objects.create_user("stranger", password="pass-for-tests")
        self.client.force_login(stranger)

        with patch.object(tasks.keep_title, "delay") as queued:
            response = self.client.post(
                reverse("unplaced_keep", args=[self.connection.pk, event.pk])
            )

        self.assertEqual(response.status_code, 404)
        queued.assert_not_called()


@override_settings(ACTIVITYPUB_ENABLED=True, ACTIVITYPUB_DOMAIN="https://example.com")
class EpisodeTests(IngestTestCase):
    def setUp(self):
        super().setUp()
        self.show = TvShow.objects.create(tmdb_id=1399, title="Game of Thrones")
        self.season = TvSeason.objects.create(
            show=self.show, season_number=1, episode_count=3, translations={}, credits_read=True
        )
        self.episodes = [
            TvEpisode.objects.create(season=self.season, episode_number=number)
            for number in (1, 2, 3)
        ]
        later = TvSeason.objects.create(
            show=self.show, season_number=2, episode_count=1, translations={}, credits_read=True
        )
        TvEpisode.objects.create(season=later, episode_number=1)

    def together(self, verb, numbers, seen=AN_EVENING):
        events = [
            InboxEvent.objects.create(
                connection=self.connection,
                body=an_event(verb, an_episode(number=number, seen=seen), series=A_SERIES),
            )
            for number in numbers
        ]
        with patch("fedi.utils.enqueue_fanout") as fanout:
            with self.captureOnCommitCallbacks(execute=True):
                ingest.process(events[0])
                for event in events[1:]:
                    ingest.process(InboxEvent.objects.get(pk=event.pk))
        self.fanout = fanout
        return [InboxEvent.objects.get(pk=event.pk) for event in events]

    def notes(self):
        return FediActivity.objects.filter(actor__user=self.user, payload__object__type="Note")

    def ticks(self):
        return TvWatch.objects.filter(user=self.user, episode__isnull=False)

    def test_an_episode_played_tonight_keeps_its_time_and_joins_the_evening(self):
        now = nine_tonight()
        played = now - datetime.timedelta(minutes=30)
        with frozen_at(now):
            self.arrive(
                an_event("watched", an_episode(number=1, seen=played.isoformat()), series=A_SERIES)
            )
            self.arrive(an_event("watched", an_episode(number=2, seen=tonight()), series=A_SERIES))

        first = self.ticks().get(episode=self.episodes[0])
        self.assertEqual(first.watched_date, played)
        self.assertEqual(len({tick.session_id for tick in self.ticks()}), 1)
        self.assertEqual(self.notes().count(), 1)

    def test_a_whole_season_marked_played_is_one_season_viewing_sent_once(self):
        events = self.together("marked_watched", (1, 2, 3), seen=tonight())

        self.assertEqual({event.status for event in events}, {InboxEvent.PROCESSED})
        self.assertEqual(self.ticks().count(), 3)
        season = TvWatch.objects.get(user=self.user, season=self.season)
        self.assertEqual(season.source, SOURCE_JELLYFIN)
        self.assertEqual(self.notes().count(), 1)
        self.assertEqual(season.activity_id, self.notes().get().pk)
        self.assertEqual(self.fanout.call_count, 1)
        self.assertEqual({tick.source for tick in self.ticks()}, {SOURCE_JELLYFIN})
        self.assertNotIn("", set(self.ticks().values_list("source_ref", flat=True)))

    def test_a_few_episodes_marked_played_are_one_evening(self):
        self.together("marked_watched", (1, 2), seen=tonight())

        self.assertFalse(TvWatch.objects.filter(user=self.user, season=self.season).exists())
        self.assertEqual(len({tick.session_id for tick in self.ticks()}), 1)
        self.assertEqual(self.notes().count(), 1)
        self.assertEqual(self.fanout.call_count, 1)

    def test_a_season_marked_played_completes_only_what_was_missing(self):
        self.arrive(an_event("watched", an_episode(number=1, seen=AN_EVENING), series=A_SERIES))

        events = self.together("marked_watched", (1, 2, 3), seen=tonight())

        self.assertEqual(self.ticks().count(), 3)
        self.assertEqual(events[0].status, InboxEvent.IGNORED)
        self.assertEqual(events[1].status, InboxEvent.PROCESSED)

    def test_a_season_all_seen_marked_again_waits_as_a_rewatch_and_kept_is_one_post(self):
        self.together("marked_watched", (1, 2, 3), seen=AN_EVENING)
        notes = self.notes().count()

        again = self.together("marked_watched", (1, 2, 3), seen=tonight())

        self.assertEqual({event.held for event in again}, {Held.REWATCH})
        self.assertEqual(self.ticks().count(), 3)
        links.keep_held(connection=self.connection, event_pk=again[1].pk)

        self.assertEqual(
            {e.status for e in InboxEvent.objects.filter(pk__in=[e.pk for e in again])},
            {InboxEvent.PROCESSED},
        )
        self.assertEqual(TvWatch.objects.filter(user=self.user, season=self.season).count(), 2)
        self.assertEqual(self.notes().count(), notes + 1)

    def test_a_sibling_read_after_its_mark_was_written_writes_nothing_more(self):
        events = self.together("marked_watched", (1, 2, 3), seen=tonight())

        ingest.process(events[2])

        self.assertEqual(self.ticks().count(), 3)
        self.assertEqual(self.notes().count(), 1)

    def test_an_unmark_an_hour_on_keeps_the_post_and_takes_the_episode_off(self):
        self.together("marked_watched", (1, 2), seen=AN_EVENING)
        long_ago = timezone.now() - CORRECTION_WINDOW * 2
        FediActivity.objects.filter(actor__user=self.user).update(created_at=long_ago)
        TvWatch.objects.filter(user=self.user).update(created_at=long_ago)

        with self.captureOnCommitCallbacks(execute=True):
            self.together("marked_unwatched", (2,))

        self.assertFalse(self.ticks().filter(episode=self.episodes[1]).exists())
        self.assertTrue(TvWatch.all_viewings.filter(episode=self.episodes[1]).exists())
        self.assertFalse(FediActivity.objects.filter(actor__user=self.user, type="Delete").exists())

    def test_a_series_unmarked_an_hour_on_keeps_its_evening_post(self):
        self.together("marked_watched", (1, 2), seen=AN_EVENING)
        TvWatch.objects.filter(user=self.user).update(source_ref="")
        long_ago = timezone.now() - CORRECTION_WINDOW * 2
        FediActivity.objects.filter(actor__user=self.user).update(created_at=long_ago)
        TvWatch.objects.filter(user=self.user).update(created_at=long_ago)

        with self.captureOnCommitCallbacks(execute=True):
            self.arrive(an_event("marked_unwatched", a_series(played=False)))

        self.assertFalse(self.ticks().exists())
        self.assertEqual(TvWatch.all_viewings.filter(user=self.user).count(), 2)
        self.assertFalse(FediActivity.objects.filter(actor__user=self.user, type="Delete").exists())

    def test_a_replayed_mark_inside_one_burst_writes_each_episode_once(self):
        events = self.together("marked_watched", (1, 1, 2, 3), seen=tonight())

        self.assertEqual(self.ticks().count(), 3)
        self.assertEqual(events[1].status, InboxEvent.IGNORED)

    def test_episodes_stamped_a_moment_apart_are_one_mark(self):
        stamp = timezone.now()
        events = [
            InboxEvent.objects.create(
                connection=self.connection,
                body=an_event(
                    "marked_watched",
                    an_episode(
                        number=number,
                        seen=(stamp + datetime.timedelta(milliseconds=40 * number)).isoformat(),
                    ),
                    series=A_SERIES,
                ),
            )
            for number in (1, 2, 3)
        ]
        ingest.process(events[0])

        self.assertEqual(TvWatch.objects.filter(user=self.user, season=self.season).count(), 1)

    def test_marks_that_arrived_far_apart_are_not_one_burst(self):
        events = [
            InboxEvent.objects.create(
                connection=self.connection,
                body=an_event("marked_unwatched", an_episode(number=number), series=A_SERIES),
            )
            for number in (1, 2)
        ]
        InboxEvent.objects.filter(pk=events[1].pk).update(
            created_at=timezone.now() - datetime.timedelta(hours=3)
        )

        ingest.process(events[0])

        self.assertEqual(InboxEvent.objects.get(pk=events[1].pk).status, InboxEvent.RECEIVED)

    def test_a_season_with_an_episode_held_back_is_not_called_watched_through(self):
        self.together("marked_watched", (3,), seen=tonight())
        with self.captureOnCommitCallbacks(execute=True):
            remove_tv_viewing(self.ticks().get())

        events = self.together("marked_watched", (1, 2, 3), seen=tonight())

        self.assertEqual(events[2].held, Held.TAKEN_BACK)
        self.assertFalse(TvWatch.objects.filter(user=self.user, season=self.season).exists())
        self.assertEqual(self.ticks().count(), 2)

    def test_a_whole_series_marked_again_waits_and_is_kept_as_one_rewatch(self):
        self.arrive(an_event("marked_watched", a_series(seen=AN_EVENING)))
        notes = self.notes().count()

        event = self.arrive(an_event("marked_watched", a_series(seen=tonight())))
        self.assertEqual(event.held, Held.REWATCH)
        links.keep_held(connection=self.connection, event_pk=event.pk)

        event.refresh_from_db()
        self.assertEqual(event.status, InboxEvent.PROCESSED)
        self.assertEqual(TvWatch.objects.filter(user=self.user, show=self.show).count(), 2)
        self.assertEqual(self.notes().count(), notes + 1)

    def test_a_season_seen_again_is_asked_about_once_however_its_episodes_were_stamped(self):
        self.together("marked_watched", (1, 2, 3), seen=AN_EVENING)
        stamp = timezone.now()
        for number in (1, 2, 3):
            InboxEvent.objects.create(
                connection=self.connection,
                body=an_event(
                    "marked_watched",
                    an_episode(
                        number=number, seen=(stamp + datetime.timedelta(seconds=number)).isoformat()
                    ),
                    series=A_SERIES,
                ),
                status=InboxEvent.UNRESOLVED,
                held=Held.REWATCH,
            )

        self.assertEqual(len(unplaced.read_unplaced(self.connection).others), 1)
