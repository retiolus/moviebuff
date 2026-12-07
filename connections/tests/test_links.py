"""A member saying what their server reported, and what that writes and suggests."""

import datetime
from unittest.mock import patch

import requests
from celery.exceptions import Retry
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.db import IntegrityError, connection, transaction
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from connections import ingest, links, tasks, unplaced
from connections.known_services import PLEX
from connections.models import InboxEvent, MediaServerConnection, TitleLink
from connections.tests.test_ingest import (
    AN_EVENING,
    THEIR_ACCOUNT,
    IngestTestCase,
    a_film,
    an_episode,
    an_event,
)
from connectors.plugin_payload import read
from fedi.audience import Visibility
from fedi.models import FediActivity
from moviebuff.catalogue_search import Found
from moviebuff.viewings import EARLY_SCREENINGS, Held
from movies.merging import movie_merging
from movies.models import Movie, Watched
from tv.models import (
    TvEpisode,
    TvProgress,
    TvSeason,
    TvShow,
    TvWatch,
    TvWatchlist,
    TvWatchSession,
)
from tv.services.progress import set_progress
from tv.services.removals import remove_viewing
from tv.services.viewings import quick_watch
from tv.services.watchlist import set_watchlist
from users.models import UserProfile

ONE_PIECE = {"type": "Series", "name": "One Piece", "provider_ids": {"Tmdb": "37854"}}
NOBODY_KNOWS = {"type": "Series", "name": "Nobody Knows", "provider_ids": {}}


def s22(number, kind="watched", *, rating=None, seen=AN_EVENING):
    item = an_episode(season=22, number=number, title="ToonsHub", seen=seen)
    item["state"]["rating"] = rating
    return an_event(kind, item, series=ONE_PIECE)


class LinkCase(IngestTestCase):
    """One Piece as TMDB numbers it: its season 22 runs from episode 1089."""

    def setUp(self):
        super().setUp()
        cache.clear()
        UserProfile.objects.update_or_create(
            user=self.user, defaults={"default_visibility": Visibility.PUBLIC}
        )
        self.show = TvShow.objects.create(tmdb_id=37854, title="One Piece", translations={})
        self.season = TvSeason.objects.create(
            show=self.show, season_number=22, episode_count=20, translations={}, credits_read=True
        )
        self.episodes = {
            number: TvEpisode.objects.create(
                season=self.season,
                episode_number=number,
                tmdb_episode_id=number,
                name=f"Episode {number}",
                air_date="2026-01-01",
            )
            for number in range(1089, 1109)
        }

    def stranded(self, body, *, days_ago=0, connection=None):
        event = InboxEvent.objects.create(
            connection=connection or self.connection,
            body=body,
            status=InboxEvent.UNRESOLVED,
            summary="Stranded",
        )
        if days_ago:
            when = timezone.now() - datetime.timedelta(days=days_ago)
            InboxEvent.objects.filter(pk=event.pk).update(created_at=when)
            event.refresh_from_db()
        return event

    def confirm(self, *pairs, whole_season=False):
        with self.captureOnCommitCallbacks(execute=True):
            return links.confirm_episodes(
                connection=self.connection, pairs=list(pairs), whole_season=whole_season
            )

    def notes(self):
        return FediActivity.objects.filter(actor__user=self.user, payload__object__type="Note")


class ConfirmEpisodesTests(LinkCase):
    def test_confirming_writes_the_viewing_on_the_chosen_episode(self):
        event = self.stranded(s22(8))
        episode = self.episodes[1096]

        landed = self.confirm((event.pk, episode.pk))

        self.assertEqual(landed.logged, 1)
        self.assertEqual(TvWatch.objects.get().episode, episode)
        event.refresh_from_db()
        self.assertEqual(event.status, InboxEvent.PROCESSED)

    def test_confirming_takes_the_series_off_the_watchlist(self):
        event = self.stranded(s22(8), days_ago=20)
        entry = set_watchlist(self.user, self.show)
        TvWatchlist.objects.filter(pk=entry.pk).update(
            added_date=timezone.now() - datetime.timedelta(days=365)
        )

        self.confirm((event.pk, self.episodes[1096].pk))

        self.assertFalse(TvWatchlist.objects.live().filter(user=self.user).exists())

    def test_the_viewing_is_dated_on_the_day_it_was_played(self):
        event = self.stranded(s22(8), days_ago=20)

        self.confirm((event.pk, self.episodes[1096].pk))

        watch = TvWatch.objects.get()
        self.assertEqual(timezone.localdate(watch.watched_date), datetime.date(2026, 8, 20))
        self.assertEqual(timezone.localtime(watch.watched_date).hour, 0)

    def test_episodes_played_on_several_days_are_one_note_dated_by_the_last(self):
        days = ["2026-08-17T20:00:00Z", "2026-08-19T20:00:00Z", "2026-08-19T21:00:00Z"]
        events = [self.stranded(s22(8 + i, seen=day)) for i, day in enumerate(days)]

        self.confirm(*[(event.pk, self.episodes[1096 + i].pk) for i, event in enumerate(events)])

        self.assertEqual(self.notes().count(), 1)
        self.assertEqual(
            sorted(timezone.localdate(w.watched_date) for w in TvWatch.objects.all()),
            [datetime.date(2026, 8, 17), datetime.date(2026, 8, 19), datetime.date(2026, 8, 19)],
        )
        run = TvWatchSession.objects.get()
        self.assertEqual(timezone.localdate(run.last_tick_at), datetime.date(2026, 8, 19))

    def test_several_confirmed_at_once_are_one_note(self):
        tonight = timezone.now().isoformat()
        events = [self.stranded(s22(number, seen=tonight)) for number in (8, 9, 10)]

        self.confirm(
            *[(event.pk, self.episodes[1088 + 8 + i].pk) for i, event in enumerate(events)]
        )

        self.assertEqual(self.notes().count(), 1)
        self.assertEqual(TvWatch.objects.count(), 3)
        self.assertEqual(TvWatchSession.objects.count(), 1)
        self.assertFalse(self.notes().filter(backfilled=True).exists())

    def test_a_confirmation_leaves_the_run_open_tonight_alone(self):
        with self.captureOnCommitCallbacks(execute=True):
            tonight = quick_watch(self.user, self.episodes[1100]).session
        before = (tonight.last_tick_at, tonight.closed_at, tonight.episode_id)
        note_before = self.notes().get().payload
        event = self.stranded(s22(8), days_ago=20)

        self.confirm((event.pk, self.episodes[1096].pk))

        tonight.refresh_from_db()
        self.assertEqual((tonight.last_tick_at, tonight.closed_at, tonight.episode_id), before)
        self.assertEqual(self.notes().get(payload=note_before).payload, note_before)

    def test_the_next_live_tick_joins_tonights_run_and_not_the_confirmed_one(self):
        with self.captureOnCommitCallbacks(execute=True):
            tonight = quick_watch(self.user, self.episodes[1100]).session
        event = self.stranded(s22(8), days_ago=20)
        self.confirm((event.pk, self.episodes[1096].pk))

        next_tick = quick_watch(self.user, self.episodes[1101])

        self.assertEqual(next_tick.session_id, tonight.pk)

    def test_a_dropped_series_stays_dropped(self):
        TvProgress.objects.update_or_create(
            user=self.user, show=self.show, season=None, defaults={"state": TvProgress.DROPPED}
        )
        event = self.stranded(s22(8), days_ago=20)

        self.confirm((event.pk, self.episodes[1096].pk))

        self.assertEqual(
            TvProgress.objects.get(user=self.user, show=self.show, season=None).state,
            TvProgress.DROPPED,
        )

    def test_a_viewing_taken_back_that_day_waits_for_the_member(self):
        event = self.stranded(s22(8, seen=timezone.now().isoformat()))
        watch = quick_watch(self.user, self.episodes[1096])
        remove_viewing(watch)

        landed = self.confirm((event.pk, self.episodes[1096].pk))

        self.assertEqual(landed.logged, 0)
        event.refresh_from_db()
        self.assertEqual((event.status, event.held), (InboxEvent.UNRESOLVED, Held.TAKEN_BACK))
        self.assertFalse(TvWatch.objects.exists())

    def test_a_viewing_taken_back_another_day_does_not_hold_this_one(self):
        event = self.stranded(s22(8))
        remove_viewing(quick_watch(self.user, self.episodes[1096]))

        landed = self.confirm((event.pk, self.episodes[1096].pk))

        self.assertEqual(landed.logged, 1)

    def test_an_undated_viewing_takes_the_day_it_was_played(self):
        TvWatch.objects.create(
            user=self.user, episode=self.episodes[1096], watched_precision="unknown"
        )
        event = self.stranded(s22(8))

        self.confirm((event.pk, self.episodes[1096].pk))

        watch = TvWatch.objects.get()
        self.assertEqual(timezone.localdate(watch.watched_date), datetime.date(2026, 8, 20))

    def test_an_episode_dated_after_a_drop_takes_the_drop_back(self):
        set_progress(self.user, self.show, TvProgress.DROPPED)
        event = self.stranded(s22(8, seen=timezone.now().isoformat()))
        TvProgress.objects.filter(user=self.user).update(
            updated_at=timezone.now() - datetime.timedelta(days=2)
        )

        self.confirm((event.pk, self.episodes[1096].pk))

        self.assertFalse(
            TvProgress.objects.live().filter(user=self.user, state=TvProgress.DROPPED).exists()
        )

    def test_an_episode_already_logged_is_not_logged_twice(self):
        quick_watch(self.user, self.episodes[1096])
        event = self.stranded(s22(8))

        self.assertEqual(self.confirm((event.pk, self.episodes[1096].pk)).logged, 0)
        self.assertEqual(TvWatch.objects.count(), 1)

    def test_an_episode_not_out_yet_is_refused(self):
        event = self.stranded(s22(8))
        too_far = timezone.localdate() + EARLY_SCREENINGS + datetime.timedelta(days=1)
        TvEpisode.objects.filter(pk=self.episodes[1096].pk).update(air_date=too_far)

        with self.assertRaises(links.Refused):
            self.confirm((event.pk, self.episodes[1096].pk))
        self.assertFalse(TitleLink.objects.exists())

    def test_pressing_twice_writes_once(self):
        event = self.stranded(s22(8))

        self.confirm((event.pk, self.episodes[1096].pk))
        second = self.confirm((event.pk, self.episodes[1096].pk))

        self.assertEqual(second.logged, 0)
        self.assertEqual(TvWatch.objects.count(), 1)

    def test_an_event_of_somebody_elses_connection_is_passed_over(self):
        other = get_user_model().objects.create_user("other", password="pass-for-tests")
        elsewhere = MediaServerConnection.objects.create(
            user=other, remote_user_id=THEIR_ACCOUNT, remote_user_name="Reader"
        )
        theirs = self.stranded(s22(8), connection=elsewhere)

        self.assertEqual(self.confirm((theirs.pk, self.episodes[1096].pk)).logged, 0)
        theirs.refresh_from_db()
        self.assertEqual(theirs.status, InboxEvent.UNRESOLVED)
        self.assertFalse(TitleLink.objects.exists())

    def test_an_item_taken_back_since_is_not_written_from_a_page_left_open(self):
        event = self.stranded(s22(8))
        self.stranded(s22(8, "marked_unwatched"))

        self.assertEqual(self.confirm((event.pk, self.episodes[1096].pk)).logged, 0)
        self.assertFalse(TvWatch.objects.exists())

    def test_every_event_of_a_title_leaves_the_list(self):
        first = self.stranded(s22(8))
        second = self.stranded(s22(8))

        self.confirm((first.pk, self.episodes[1096].pk))

        self.assertEqual(TvWatch.objects.count(), 1)
        first.refresh_from_db()
        second.refresh_from_db()
        self.assertEqual({first.status, second.status}, {InboxEvent.PROCESSED})

    def test_a_waiting_rating_is_filled_in_beside_the_evening(self):
        event = self.stranded(s22(8))
        rated = self.stranded(s22(8, "rated", rating=8.0))

        self.confirm((event.pk, self.episodes[1096].pk))

        rated.refresh_from_db()
        self.assertEqual(rated.status, InboxEvent.PROCESSED)
        watch = TvWatch.objects.get()
        self.assertEqual(watch.rating, 4.0)
        # Watched that evening, and rated: the evening's post and the rating's own.
        self.assertIsNotNone(watch.session)
        self.assertEqual(self.notes().count(), 2)
        self.assertEqual(watch.activity.payload["object"]["tv"]["post"], "rating")

    def test_a_waiting_plex_ten_is_five_stars_once_linked(self):
        MediaServerConnection.objects.filter(pk=self.connection.pk).update(service=PLEX)
        self.connection.refresh_from_db()
        event = self.stranded(s22(8))
        self.stranded(s22(8, "rated", rating=10.0))

        self.confirm((event.pk, self.episodes[1096].pk))

        self.assertEqual(TvWatch.objects.get().rating, 5.0)

    def test_a_graded_episode_stays_in_its_evening_and_posts_its_grade(self):
        event = self.stranded(s22(8))
        self.stranded(s22(8, "rated", rating=8.0))
        other = self.stranded(s22(9))

        self.confirm((event.pk, self.episodes[1096].pk), (other.pk, self.episodes[1097].pk))

        run = TvWatchSession.objects.get()
        self.assertEqual(
            {tick.episode for tick in run.ticks.all()}, {self.episodes[1096], self.episodes[1097]}
        )
        self.assertEqual(self.notes().count(), 2)


class WhoIsToldTests(LinkCase):
    def test_an_old_viewing_goes_out_to_whom_the_member_chose_without_being_sent(self):
        UserProfile.objects.filter(user=self.user).update(default_visibility=Visibility.FOLLOWERS)
        self.user.refresh_from_db()
        old = self.stranded(s22(8), days_ago=20)

        self.confirm((old.pk, self.episodes[1096].pk))

        self.assertEqual(TvWatchSession.objects.get().visibility, Visibility.FOLLOWERS)
        self.assertTrue(self.notes().get().backfilled)

    def test_a_viewing_of_last_week_confirmed_today_is_sent(self):
        last_week = (timezone.now() - datetime.timedelta(days=7)).isoformat()
        event = self.stranded(s22(8, seen=last_week), days_ago=7)

        self.confirm((event.pk, self.episodes[1096].pk))

        self.assertEqual(TvWatchSession.objects.get().visibility, Visibility.PUBLIC)
        self.assertFalse(self.notes().get().backfilled)


class LaterEventsTests(LinkCase):
    def test_a_replay_of_a_confirmed_title_lands_on_the_same_row(self):
        event = self.stranded(s22(8))
        self.confirm((event.pk, self.episodes[1096].pk))

        replay = InboxEvent.objects.create(connection=self.connection, body=s22(8))
        ingest.process(replay)

        self.assertEqual(TvWatch.objects.count(), 1)

    def test_taking_a_confirmed_title_back_finds_what_was_written(self):
        event = self.stranded(s22(8))
        self.confirm((event.pk, self.episodes[1096].pk))

        back = InboxEvent.objects.create(
            connection=self.connection, body=s22(8, "marked_unwatched")
        )
        ingest.process(back)

        self.assertEqual(back.status, InboxEvent.PROCESSED)
        self.assertFalse(TvWatch.objects.exists())

    def test_a_link_answers_before_anything_is_looked_up(self):
        TitleLink.objects.create(
            connection=self.connection,
            key=unplaced.item_key(read(s22(8))),
            series_key="tmdb:37854",
            season_number=22,
            episode_number=8,
            episode=self.episodes[1096],
        )

        event = InboxEvent.objects.create(connection=self.connection, body=s22(8))
        ingest.process(event)

        self.assertEqual(event.status, InboxEvent.PROCESSED)
        self.assertEqual(TvWatch.objects.get().episode, self.episodes[1096])

    def test_without_the_box_ticked_the_next_episode_still_asks(self):
        event = self.stranded(s22(8))
        self.confirm((event.pk, self.episodes[1096].pk))

        with patch("connections.entries.episode_at", return_value=None):
            with patch("connections.ingest.prepare"):
                following = InboxEvent.objects.create(connection=self.connection, body=s22(9))
                ingest.process(following)

        self.assertEqual(following.status, InboxEvent.UNRESOLVED)

    def test_with_the_box_ticked_the_next_episode_lands_and_is_announced(self):
        event = self.stranded(s22(8))
        self.confirm((event.pk, self.episodes[1096].pk), whole_season=True)
        link = TitleLink.objects.get(season__isnull=False)
        self.assertEqual(link.offset, 1088)

        following = InboxEvent.objects.create(connection=self.connection, body=s22(9))
        with self.captureOnCommitCallbacks(execute=True):
            ingest.process(following)

        self.assertEqual(following.status, InboxEvent.PROCESSED)
        self.assertEqual(TvWatch.objects.filter(episode=self.episodes[1097]).count(), 1)

    def test_a_whole_season_is_refused_when_the_distances_differ(self):
        first = self.stranded(s22(8))
        second = self.stranded(s22(9))

        landed = self.confirm(
            (first.pk, self.episodes[1096].pk),
            (second.pk, self.episodes[1100].pk),
            whole_season=True,
        )

        self.assertTrue(landed.season_refused)
        self.assertFalse(TitleLink.objects.filter(season__isnull=False).exists())

    def test_a_link_belongs_to_one_connection(self):
        event = self.stranded(s22(8))
        self.confirm((event.pk, self.episodes[1096].pk))
        other = get_user_model().objects.create_user("other", password="pass-for-tests")
        elsewhere = MediaServerConnection.objects.create(
            user=other, remote_user_id=THEIR_ACCOUNT, remote_user_name="Reader"
        )

        self.assertFalse(links.what_was_said(elsewhere, read(s22(8))).answers)

    def test_forgetting_a_link_leaves_what_it_wrote(self):
        event = self.stranded(s22(8))
        self.confirm((event.pk, self.episodes[1096].pk))

        links.unlink(connection=self.connection, link_pk=TitleLink.objects.get().pk)

        self.assertFalse(TitleLink.objects.exists())
        self.assertEqual(TvWatch.objects.count(), 1)


class SuggestionTests(LinkCase):
    def group(self):
        return unplaced.read_unplaced(self.connection).groups[0]

    def test_the_episode_after_the_last_one_watched_is_suggested(self):
        quick_watch(self.user, self.episodes[1095])
        self.stranded(s22(8))

        self.assertEqual(self.group().items[0].proposal, self.episodes[1096])

    def test_several_waiting_each_get_the_next_one_along(self):
        quick_watch(self.user, self.episodes[1095])
        self.stranded(s22(8))
        self.stranded(s22(9))
        self.stranded(s22(11))

        self.assertEqual(
            [item.proposal for item in self.group().items],
            [self.episodes[1096], self.episodes[1097], self.episodes[1099]],
        )
        self.assertTrue(self.group().one_offset)

    def test_a_link_nearby_outranks_the_last_viewing(self):
        first = self.stranded(s22(8))
        self.confirm((first.pk, self.episodes[1096].pk))
        quick_watch(self.user, self.episodes[1102])
        self.stranded(s22(9))

        self.assertEqual(self.group().items[0].proposal, self.episodes[1097])

    def test_nothing_watched_and_nothing_linked_suggests_nothing(self):
        self.stranded(s22(8))

        self.assertIsNone(self.group().items[0].proposal)

    def test_an_episode_not_out_yet_is_not_suggested(self):
        quick_watch(self.user, self.episodes[1095])
        tomorrow = timezone.localdate() + datetime.timedelta(days=1)
        TvEpisode.objects.filter(pk=self.episodes[1096].pk).update(air_date=tomorrow)
        self.stranded(s22(8))

        self.assertIsNone(self.group().items[0].proposal)

    def test_the_episode_after_a_seasons_last_is_the_next_seasons_first(self):
        next_season = TvSeason.objects.create(
            show=self.show, season_number=23, episode_count=1, translations={}, credits_read=True
        )
        first = TvEpisode.objects.create(
            season=next_season, episode_number=1156, tmdb_episode_id=1156, air_date="2026-01-01"
        )
        quick_watch(self.user, self.episodes[1108])
        self.stranded(s22(8))

        self.assertEqual(self.group().items[0].proposal, first)
        self.assertTrue(self.group().one_offset)

    def test_a_title_taken_back_is_not_asked_about(self):
        self.stranded(s22(8))
        self.stranded(s22(8, "marked_unwatched"))

        self.assertEqual(unplaced.read_unplaced(self.connection).groups, [])

    def test_a_title_only_rated_is_not_asked_about(self):
        self.stranded(s22(8, "rated", rating=8.0))

        self.assertEqual(unplaced.read_unplaced(self.connection).groups, [])

    def test_two_episodes_with_the_same_junk_title_are_two_items(self):
        self.stranded(
            an_event(
                "watched",
                {
                    "type": "Episode",
                    "name": "ToonsHub",
                    "season": 1,
                    "episode": 1,
                    "provider_ids": {},
                },
                series=NOBODY_KNOWS,
            )
        )
        self.stranded(
            an_event(
                "watched",
                {
                    "type": "Episode",
                    "name": "ToonsHub",
                    "season": 1,
                    "episode": 2,
                    "provider_ids": {},
                },
                series=NOBODY_KNOWS,
            )
        )

        self.assertEqual(len(self.group().items), 2)

    def test_reading_the_panel_never_reaches_for_tmdb(self):
        # no_tmdb makes any reach for it raise, so this passing is the proof.
        self.stranded(s22(8))
        self.stranded(an_event("watched", a_film(tmdb=None, title="Nameless")))

        self.assertEqual(len(unplaced.read_unplaced(self.connection).groups), 2)


class FilmTests(LinkCase):
    def a_film_with_no_numbers(self, *, days_ago=0):
        return self.stranded(
            an_event("watched", a_film(tmdb=None, title="Nameless")), days_ago=days_ago
        )

    def test_naming_a_film_writes_the_viewing(self):
        event = self.a_film_with_no_numbers()

        links.link_film(connection=self.connection, event_pk=event.pk, tmdb_id=603)

        self.assertEqual(Watched.objects.get(user=self.user).movie, self.movie)
        event.refresh_from_db()
        self.assertEqual(event.status, InboxEvent.PROCESSED)

    def test_an_old_film_goes_out_as_the_member_chose(self):
        event = self.a_film_with_no_numbers(days_ago=20)

        links.link_film(connection=self.connection, event_pk=event.pk, tmdb_id=603)

        self.assertEqual(Watched.objects.get(user=self.user).visibility, Visibility.PUBLIC)

    def test_a_later_event_follows_the_link_and_a_take_back_finds_it(self):
        event = self.a_film_with_no_numbers()
        links.link_film(connection=self.connection, event_pk=event.pk, tmdb_id=603)

        back = InboxEvent.objects.create(
            connection=self.connection,
            body=an_event("marked_unwatched", a_film(tmdb=None, title="Nameless")),
        )
        ingest.process(back)

        self.assertEqual(back.status, InboxEvent.PROCESSED)
        self.assertFalse(Watched.objects.filter(user=self.user).exists())

    def test_a_film_tmdb_cannot_give_is_asked_again(self):
        event = self.a_film_with_no_numbers()

        with (
            patch("connections.links.catalogue_movie", return_value=None),
            self.assertRaises(links.TmdbUnreachable),
        ):
            links.link_film(connection=self.connection, event_pk=event.pk, tmdb_id=999)
        event.refresh_from_db()
        self.assertEqual(event.status, InboxEvent.UNRESOLVED)

    def test_a_film_taken_back_since_is_not_written(self):
        event = self.a_film_with_no_numbers()
        self.stranded(an_event("marked_unwatched", a_film(tmdb=None, title="Nameless")))

        links.link_film(connection=self.connection, event_pk=event.pk, tmdb_id=603)

        self.assertFalse(Watched.objects.filter(user=self.user).exists())
        self.assertFalse(TitleLink.objects.exists())

    def test_a_series_named_gives_its_episodes_a_suggestion(self):
        body = an_event(
            "watched",
            {"type": "Episode", "name": "x", "season": 22, "episode": 8, "provider_ids": {}},
            series=NOBODY_KNOWS,
        )
        event = self.stranded(body)
        with (
            patch("connections.links.open_what_a_suggestion_reads"),
            patch("connections.links.ensure_show", return_value=self.show),
        ):
            links.link_series(connection=self.connection, event_pk=event.pk, tmdb_id=37854)
        quick_watch(self.user, self.episodes[1095])

        group = unplaced.read_unplaced(self.connection).groups[0]

        self.assertEqual(group.show, self.show)
        self.assertEqual(group.items[0].proposal, self.episodes[1096])


class PrepareTests(LinkCase):
    def test_an_unplaced_film_gets_what_a_search_found(self):
        hits = [
            {
                "id": 603,
                "title": "The Matrix",
                "release_date": "1999-03-30",
                "poster_path": "/a.jpg",
            }
        ] * 5
        with patch(
            "connections.preparing.catalogue_search.find", return_value=Found(hits=hits)
        ) as find:
            event = InboxEvent.objects.create(
                connection=self.connection, body=an_event("watched", a_film(tmdb=None))
            )
            ingest.process(event)

        self.assertEqual(event.status, InboxEvent.UNRESOLVED)
        self.assertEqual(find.call_args.args[:2], ("The Matrix 1999", "movie"))
        event.refresh_from_db()
        self.assertEqual(len(event.candidates), 3)
        self.assertEqual(event.candidates[0]["tmdb_id"], 603)

    def test_a_search_that_fails_still_settles_the_event(self):
        with patch(
            "connections.preparing.catalogue_search.find",
            side_effect=requests.ConnectionError("down"),
        ):
            event = InboxEvent.objects.create(
                connection=self.connection, body=an_event("watched", a_film(tmdb=None))
            )
            ingest.process(event)

        self.assertEqual(event.status, InboxEvent.UNRESOLVED)


class RetentionTests(LinkCase):
    def test_a_question_outlives_the_history_around_it(self):
        waiting = self.stranded(s22(8))
        for _spent in range(ingest.KEPT_EVENTS + 3):
            InboxEvent.objects.create(connection=self.connection, body="{}", status="processed")

        ingest._forget_the_oldest(self.connection)

        self.assertTrue(InboxEvent.objects.filter(pk=waiting.pk).exists())
        self.assertEqual(
            self.connection.events.exclude(status=InboxEvent.UNRESOLVED).count(),
            ingest.KEPT_EVENTS,
        )

    def test_questions_are_capped_too(self):
        with patch.object(ingest, "KEPT_UNPLACED", 2):
            oldest = self.stranded(s22(1))
            self.stranded(s22(2))
            self.stranded(s22(3))

            ingest._forget_the_oldest(self.connection)

        self.assertFalse(InboxEvent.objects.filter(pk=oldest.pk).exists())
        self.assertEqual(self.connection.events.count(), 2)


class NamingTaskTests(LinkCase):
    def test_tmdb_being_out_is_asked_again_rather_than_lost(self):
        event = self.stranded(an_event("watched", a_film(tmdb=None, title="Nameless")))

        with (
            patch("connections.links.catalogue_movie", return_value=None),
            patch.object(tasks.name_title, "retry", side_effect=Retry()) as retry,
            self.assertRaises(Retry),
        ):
            tasks.name_title(self.connection.pk, event.pk, 999)

        retry.assert_called_once()
        event.refresh_from_db()
        self.assertEqual(event.status, InboxEvent.UNRESOLVED)

    def test_a_connection_gone_meanwhile_is_nothing_to_do(self):
        tasks.name_title(self.connection.pk + 999, 1, 603)

        self.assertFalse(Watched.objects.exists())


class SetAsideTests(LinkCase):
    def test_a_season_marked_whole_leaves_the_list_and_writes_nothing(self):
        event = self.stranded(
            an_event(
                "marked_watched",
                {"type": "Season", "name": "S", "season": 2, "provider_ids": {}},
            )
        )

        links.set_aside(connection=self.connection, event_pk=event.pk)

        event.refresh_from_db()
        self.assertEqual(event.status, InboxEvent.IGNORED)
        self.assertEqual(unplaced.read_unplaced(self.connection).others, [])


class TitleLinkModelTests(LinkCase):
    def test_a_link_names_exactly_one_thing(self):
        with self.assertRaises(IntegrityError), transaction.atomic():
            TitleLink.objects.create(connection=self.connection, key="nothing")
        with self.assertRaises(IntegrityError), transaction.atomic():
            TitleLink.objects.create(
                connection=self.connection,
                key="two",
                movie=self.movie,
                episode=self.episodes[1096],
            )

    def test_one_title_has_one_link_per_connection(self):
        TitleLink.objects.create(connection=self.connection, key="k", movie=self.movie)
        with self.assertRaises(IntegrityError), transaction.atomic():
            TitleLink.objects.create(connection=self.connection, key="k", movie=self.movie)


class NothingFallsThroughTests(LinkCase):
    def linked_season(self, *, offset=1088):
        return TitleLink.objects.create(
            connection=self.connection,
            key=unplaced.season_key("tmdb:37854", 22),
            series_key="tmdb:37854",
            season_number=22,
            season=self.season,
            offset=offset,
        )

    def test_a_season_link_with_no_such_episode_is_asked_rather_than_guessed(self):
        # TMDB's own S22E30 means nothing about a season the member said is numbered
        # another way, and logging it would announce an episode they never watched.
        self.linked_season()
        TvEpisode.objects.create(
            season=self.season, episode_number=30, tmdb_episode_id=30, air_date="2026-01-01"
        )
        event = InboxEvent.objects.create(connection=self.connection, body=s22(30))

        with (
            patch("connections.links.episode_on_tmdb", return_value=None),
            patch("connections.ingest.prepare"),
        ):
            ingest.process(event)

        self.assertEqual(event.status, InboxEvent.UNRESOLVED)
        self.assertFalse(TvWatch.objects.exists())

    def test_a_season_link_logs_what_may_be_logged_by_hand_and_nothing_further(self):
        self.linked_season()
        today = timezone.localdate()
        # As when logged by hand: a press screening, not an episode months away.
        for ahead, status in (
            (EARLY_SCREENINGS + datetime.timedelta(days=1), InboxEvent.UNRESOLVED),
            (datetime.timedelta(days=1), InboxEvent.PROCESSED),
        ):
            with self.subTest(ahead=ahead):
                TvEpisode.objects.filter(pk=self.episodes[1097].pk).update(air_date=today + ahead)
                event = InboxEvent.objects.create(connection=self.connection, body=s22(9))

                with patch("connections.ingest.prepare"):
                    ingest.process(event)

                self.assertEqual(event.status, status)
                self.assertEqual(TvWatch.objects.exists(), status == InboxEvent.PROCESSED)


class NumberlessLibraryTests(LinkCase):
    def nameless(self, number, *, title="ToonsHub", kind="watched"):
        return an_event(
            kind,
            {
                "type": "Episode",
                "name": title,
                "season": 22,
                "episode": number,
                "provider_ids": {},
                "state": {"played": True, "played_at": "2026-11-03T21:51:54.0000000Z"},
            },
            series=NOBODY_KNOWS,
        )

    def setUp(self):
        super().setUp()
        TitleLink.objects.create(
            connection=self.connection,
            key=unplaced.series_link_key("title:Nobody Knows"),
            series_key="title:Nobody Knows",
            show=self.show,
        )

    def test_two_episodes_with_one_name_are_both_written(self):
        first = self.stranded(self.nameless(1))
        second = self.stranded(self.nameless(2))

        landed = self.confirm(
            (first.pk, self.episodes[1089].pk), (second.pk, self.episodes[1090].pk)
        )

        self.assertEqual(landed.logged, 2)
        self.assertEqual(TvWatch.objects.count(), 2)

    def test_a_season_link_writes_both_too(self):
        first = self.stranded(self.nameless(1))
        self.confirm((first.pk, self.episodes[1089].pk), whole_season=True)

        for number in (2, 3):
            event = InboxEvent.objects.create(
                connection=self.connection, body=self.nameless(number)
            )
            ingest.process(event)

        self.assertEqual(TvWatch.objects.count(), 3)

    def test_a_take_back_finds_it_after_the_server_renamed_the_episode(self):
        event = self.stranded(self.nameless(1))
        self.confirm((event.pk, self.episodes[1089].pk))

        back = InboxEvent.objects.create(
            connection=self.connection,
            body=self.nameless(1, title="Renamed", kind="marked_unwatched"),
        )
        ingest.process(back)

        self.assertEqual(back.status, InboxEvent.PROCESSED)
        self.assertFalse(TvWatch.objects.exists())


class AnswersThatCannotBeTests(LinkCase):
    def test_two_titles_cannot_be_one_episode(self):
        first = self.stranded(s22(8))
        second = self.stranded(s22(9))

        with self.assertRaises(links.Refused):
            self.confirm((first.pk, self.episodes[1096].pk), (second.pk, self.episodes[1096].pk))
        self.assertFalse(TvWatch.objects.exists())

    def test_one_title_cannot_be_two_episodes(self):
        event = self.stranded(s22(8))

        with self.assertRaises(links.Refused):
            self.confirm((event.pk, self.episodes[1096].pk), (event.pk, self.episodes[1097].pk))
        self.assertFalse(TitleLink.objects.exists())

    def test_an_episode_of_another_series_is_refused(self):
        other = TvShow.objects.create(tmdb_id=1, title="Other", translations={})
        season = TvSeason.objects.create(show=other, season_number=1, translations={})
        wrong = TvEpisode.objects.create(
            season=season, episode_number=1, tmdb_episode_id=999, air_date="2026-01-01"
        )
        event = self.stranded(s22(8))

        with self.assertRaises(links.Refused):
            self.confirm((event.pk, wrong.pk), whole_season=True)
        self.assertFalse(TitleLink.objects.exists())

    def test_a_film_cannot_be_an_episode(self):
        event = self.stranded(an_event("watched", a_film(tmdb=None, title="Nameless")))

        with self.assertRaises(links.Refused):
            self.confirm((event.pk, self.episodes[1096].pk))

    def test_a_correction_to_another_episode_the_same_day_lands(self):
        event = self.stranded(s22(8))
        self.confirm((event.pk, self.episodes[1096].pk))
        TvWatch.objects.update(removed_at=timezone.now())
        TitleLink.objects.all().delete()
        again = self.stranded(s22(8))

        landed = self.confirm((again.pk, self.episodes[1097].pk))

        self.assertEqual(landed.logged, 1)
        self.assertEqual(TvWatch.objects.get().episode, self.episodes[1097])


class WhatWasUndoneTests(LinkCase):
    def film(self, kind):
        return self.stranded(an_event(kind, a_film(tmdb=None, title="Nameless")))

    def test_a_film_undone_while_waiting_is_one_viewing(self):
        self.film("watched")
        self.film("marked_unwatched")
        last = self.film("watched")

        links.link_film(connection=self.connection, event_pk=last.pk, tmdb_id=603)

        self.assertEqual(Watched.objects.filter(user=self.user).count(), 1)
        self.assertFalse(self.connection.events.filter(status=InboxEvent.UNRESOLVED).exists())

    def test_an_episode_undone_while_waiting_is_dated_from_the_last_time(self):
        self.stranded(s22(8), days_ago=5)
        self.stranded(s22(8, "marked_unwatched"), days_ago=4)
        last = self.stranded(s22(8))

        self.confirm((last.pk, self.episodes[1096].pk))

        watch = TvWatch.objects.get()
        self.assertEqual(timezone.localdate(watch.watched_date), datetime.date(2026, 8, 20))
        self.assertEqual(TvWatchSession.objects.get().visibility, Visibility.PUBLIC)

    def test_an_old_film_reported_today_is_published_without_sending(self):
        event = self.stranded(
            an_event(
                "marked_watched", a_film(tmdb=None, title="Nameless", seen="2019-01-01T00:00:00Z")
            )
        )

        links.link_film(connection=self.connection, event_pk=event.pk, tmdb_id=603)

        entry = Watched.objects.get(user=self.user)
        self.assertEqual(entry.visibility, Visibility.PUBLIC)
        self.assertTrue(entry.activity.backfilled)


class WhatIsNotAskedTests(LinkCase):
    def test_a_season_no_library_has_is_not_a_title(self):
        for season in (-1, 10**30):
            with self.subTest(season):
                self.assertIsNone(
                    unplaced.item_key(
                        read(
                            an_event(
                                "watched",
                                {"type": "Episode", "name": "x", "season": season, "episode": 1},
                                series=ONE_PIECE,
                            )
                        )
                    )
                )

    def test_a_series_with_no_name_and_no_number_names_nothing(self):
        nameless = {"type": "Series", "name": "", "provider_ids": {}}
        self.assertIsNone(
            unplaced.item_key(
                read(
                    an_event(
                        "watched",
                        {"type": "Episode", "name": "x", "season": 1, "episode": 1},
                        series=nameless,
                    )
                )
            )
        )

    def test_a_take_back_of_something_unplaced_costs_no_search(self):
        with patch("connections.preparing.catalogue_search.find") as find:
            event = InboxEvent.objects.create(
                connection=self.connection,
                body=an_event("marked_unwatched", a_film(tmdb=None)),
            )
            ingest.process(event)

        find.assert_not_called()
        self.assertEqual(event.status, InboxEvent.UNRESOLVED)


class SuggestionLimitsTests(LinkCase):
    def test_one_episode_is_not_offered_twice(self):
        for source, target in ((8, 1096), (20, 1098)):
            TitleLink.objects.create(
                connection=self.connection,
                key=f"episode|tmdb:37854|22|{source}",
                series_key="tmdb:37854",
                season_number=22,
                episode_number=source,
                episode=self.episodes[target],
            )
        self.stranded(s22(9))
        self.stranded(s22(19))

        group = unplaced.read_unplaced(self.connection).groups[0]

        proposals = [item.proposal for item in group.items]
        self.assertEqual(proposals.count(self.episodes[1097]), 1)
        self.assertIn(None, proposals)

    def test_different_distances_offer_no_whole_season(self):
        TitleLink.objects.create(
            connection=self.connection,
            key="episode|tmdb:37854|22|8",
            series_key="tmdb:37854",
            season_number=22,
            episode_number=8,
            episode=self.episodes[1090],
        )
        TitleLink.objects.create(
            connection=self.connection,
            key="episode|tmdb:37854|22|12",
            series_key="tmdb:37854",
            season_number=22,
            episode_number=12,
            episode=self.episodes[1100],
        )
        self.stranded(s22(7))
        self.stranded(s22(13))

        self.assertFalse(unplaced.read_unplaced(self.connection).groups[0].one_offset)

    def test_candidates_are_found_on_whichever_event_has_them(self):
        first = self.stranded(an_event("watched", a_film(tmdb=None, title="Nameless")))
        InboxEvent.objects.filter(pk=first.pk).update(
            candidates=[{"tmdb_id": 603, "title": "T", "year": "", "poster_path": ""}]
        )
        self.stranded(an_event("watched", a_film(tmdb=None, title="Nameless")))

        self.assertEqual(
            unplaced.read_unplaced(self.connection).groups[0].candidates[0]["tmdb_id"], 603
        )

    def test_a_season_shows_a_page_of_its_episodes_and_says_how_many_wait(self):
        quick_watch(self.user, self.episodes[1089])
        for number in range(1, unplaced.ITEMS_SHOWN + 4):
            self.stranded(s22(number))

        group = unplaced.read_unplaced(self.connection).groups[0]

        self.assertEqual(len(group.items), unplaced.ITEMS_SHOWN)
        self.assertEqual(group.more_waiting, 3)

    def test_many_seasons_waiting_cost_no_more_than_those_shown(self):
        def asking(count):
            InboxEvent.objects.all().delete()
            for season in range(count):
                self.stranded(
                    an_event(
                        "watched",
                        an_episode(season=season + 1, number=1, title="x"),
                        series=ONE_PIECE,
                    )
                )
            with CaptureQueriesContext(connection) as queries:
                found = unplaced.read_unplaced(self.connection)
            return len(queries), found

        few, shown = asking(unplaced.GROUPS_SHOWN)
        many, found = asking(unplaced.GROUPS_SHOWN * 3)

        self.assertEqual(few, many)
        self.assertEqual(len(shown.groups), unplaced.GROUPS_SHOWN)
        self.assertEqual(found.more_groups, unplaced.GROUPS_SHOWN * 2)


class MergedFilmTests(LinkCase):
    def test_a_link_follows_a_film_into_the_one_it_was_merged_with(self):
        dropped = Movie.objects.create(tmdb_id=999, title="Duplicate", last_updated=1)
        link = TitleLink.objects.create(connection=self.connection, key="k", movie=dropped)

        movie_merging.send(sender=Movie, keep=self.movie, drop=dropped)

        link.refresh_from_db()
        self.assertEqual(link.movie, self.movie)


class NamingGuardsTests(LinkCase):
    def test_a_film_id_on_an_episode_event_writes_nothing(self):
        event = self.stranded(s22(8))

        links.link_film(connection=self.connection, event_pk=event.pk, tmdb_id=603)

        self.assertFalse(TitleLink.objects.exists())
        self.assertFalse(Watched.objects.exists())

    def test_a_series_id_on_a_film_event_writes_nothing(self):
        event = self.stranded(an_event("watched", a_film(tmdb=None, title="Nameless")))

        with patch("connections.links.ensure_show", return_value=self.show):
            links.link_series(connection=self.connection, event_pk=event.pk, tmdb_id=37854)

        self.assertFalse(TitleLink.objects.exists())

    def test_a_series_taken_back_since_is_not_linked(self):
        event = self.stranded(s22(8))
        self.stranded(s22(8, "marked_unwatched"))

        with patch("connections.links.ensure_show", return_value=self.show):
            links.link_series(connection=self.connection, event_pk=event.pk, tmdb_id=37854)

        self.assertFalse(TitleLink.objects.exists())

    def test_the_task_names_a_series_when_it_is_a_series(self):
        body = an_event(
            "watched",
            {"type": "Episode", "name": "x", "season": 22, "episode": 8, "provider_ids": {}},
            series=NOBODY_KNOWS,
        )
        event = self.stranded(body)
        empty = TvSeason.objects.create(show=self.show, season_number=30, translations={})

        with (
            patch("connections.links.ensure_show", return_value=self.show),
            patch("connections.preparing.ensure_show", return_value=self.show),
            patch("connections.preparing.ensure_season") as opened,
            patch("connections.preparing.episode_on_tmdb"),
        ):
            tasks.name_title(self.connection.pk, event.pk, 37854)

        self.assertEqual(TitleLink.objects.get().show, self.show)
        opened.assert_called_once_with(self.show, empty.season_number)


class TakeBackFollowsTheViewingTests(LinkCase):
    def test_it_reaches_what_was_written_though_the_link_has_changed_since(self):
        event = self.stranded(s22(8))
        self.confirm((event.pk, self.episodes[1096].pk))
        TitleLink.objects.update(episode=self.episodes[1100])

        back = InboxEvent.objects.create(
            connection=self.connection, body=s22(8, "marked_unwatched")
        )
        ingest.process(back)

        self.assertEqual(back.status, InboxEvent.PROCESSED)
        self.assertFalse(TvWatch.objects.exists())

    def test_it_reaches_a_viewing_written_before_any_link_existed(self):
        native = TvSeason.objects.create(
            show=self.show, season_number=2, translations={}, credits_read=True
        )
        episode = TvEpisode.objects.create(
            season=native, episode_number=3, tmdb_episode_id=23, air_date="2026-01-01"
        )
        body = an_event("watched", an_episode(season=2, number=3, title="x"), series=ONE_PIECE)
        ingest.process(InboxEvent.objects.create(connection=self.connection, body=body))
        self.assertEqual(TvWatch.objects.get().episode, episode)
        TitleLink.objects.create(
            connection=self.connection,
            key=unplaced.season_key("tmdb:37854", 2),
            series_key="tmdb:37854",
            season_number=2,
            season=self.season,
            offset=1090,
        )

        back = InboxEvent.objects.create(
            connection=self.connection,
            body=an_event(
                "marked_unwatched", an_episode(season=2, number=3, title="x"), series=ONE_PIECE
            ),
        )
        ingest.process(back)

        self.assertEqual(back.status, InboxEvent.PROCESSED)
        self.assertFalse(TvWatch.objects.exists())

    def test_with_nothing_written_it_falls_back_on_the_link(self):
        event = self.stranded(s22(8))
        TitleLink.objects.create(
            connection=self.connection,
            key=unplaced.item_key(read(s22(8))),
            episode=self.episodes[1096],
        )
        self.assertEqual(event.status, InboxEvent.UNRESOLVED)

        back = InboxEvent.objects.create(
            connection=self.connection, body=s22(8, "marked_unwatched")
        )
        ingest.process(back)

        self.assertEqual(back.status, InboxEvent.IGNORED)

    def test_a_replay_after_a_retraction_does_not_write_it_again(self):
        event = self.stranded(s22(8))
        self.confirm((event.pk, self.episodes[1096].pk))
        with self.captureOnCommitCallbacks(execute=True):
            remove_viewing(TvWatch.objects.get())
        notes = self.notes().count()

        replay = InboxEvent.objects.create(connection=self.connection, body=s22(8))
        with self.captureOnCommitCallbacks(execute=True):
            ingest.process(replay)

        self.assertEqual((replay.status, replay.held), (InboxEvent.UNRESOLVED, Held.TAKEN_BACK))
        self.assertFalse(TvWatch.objects.exists())
        self.assertEqual(self.notes().count(), notes)


class OneEpisodeOneTitleTests(LinkCase):
    def test_an_episode_linked_to_another_title_is_refused_across_answers(self):
        first = self.stranded(s22(8))
        second = self.stranded(s22(9))
        self.confirm((first.pk, self.episodes[1096].pk))

        with self.assertRaises(links.Refused):
            self.confirm((second.pk, self.episodes[1096].pk))

        second.refresh_from_db()
        self.assertEqual(second.status, InboxEvent.UNRESOLVED)

    def test_a_viewing_taken_back_is_counted_so_the_page_can_say_so(self):
        event = self.stranded(s22(8, seen=timezone.now().isoformat()))
        watch = quick_watch(self.user, self.episodes[1096])
        remove_viewing(watch)

        landed = self.confirm((event.pk, self.episodes[1096].pk))

        self.assertEqual((landed.linked, landed.logged, landed.withdrawn), (1, 0, 1))
        self.assertTrue(self.connection.events.filter(held=Held.TAKEN_BACK).exists())


class IdentityTests(LinkCase):
    def test_a_series_known_only_by_another_catalogue_is_named_by_that(self):
        series = {"type": "Series", "name": "", "provider_ids": {"AniDB": "42"}}
        watch = read(
            an_event(
                "watched",
                {"type": "Episode", "name": "x", "season": 1, "episode": 1},
                series=series,
            )
        )

        self.assertEqual(unplaced.series_key(watch), "anidb:42")

    def test_a_film_with_no_name_and_no_number_is_no_title(self):
        watch = read(an_event("watched", a_film(tmdb=None, title="")))

        self.assertIsNone(unplaced.item_key(watch))

    def test_candidates_are_found_on_whichever_episode_has_them(self):
        def nameless(number):
            return an_event(
                "watched",
                {"type": "Episode", "name": "x", "season": 1, "episode": number},
                series=NOBODY_KNOWS,
            )

        first = self.stranded(nameless(1))
        InboxEvent.objects.filter(pk=first.pk).update(
            candidates=[{"tmdb_id": 7, "title": "T", "year": "", "poster_path": ""}]
        )
        self.stranded(nameless(2))

        self.assertEqual(
            unplaced.read_unplaced(self.connection).groups[0].candidates[0]["tmdb_id"], 7
        )
