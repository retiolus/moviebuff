"""Reading one stored event: idempotence, pairing, and what a member typed outranking what a media
server says.
"""

import datetime
import json
from unittest.mock import Mock, patch

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from connections import ingest, services
from connections.models import InboxEvent, MediaServerConnection
from fedi.models import FediActivity
from moviebuff.catalogue_search import Found
from moviebuff.viewings import SOURCE_JELLYFIN, SOURCE_MANUAL, Held
from movies.entries import remove_viewing, shelve_movie
from movies.models import Movie, Watched, WatchedRemoval, Watchlist
from notifications.models import Notification
from tv.models import TvEpisode, TvSeason, TvShow, TvWatch, TvWatchlist
from tv.services.watchlist import set_watchlist

THEIR_ACCOUNT = "b3e1f0a24c5d4e6f8091a2b3c4d5e6f7"
SOMEBODY_ELSE = "0f9e8d7c6b5a4938271605f4e3d2c1b0"

# Built from catalogue numbers, not the media server's file id: a rebuilt library would rewrite
# evenings.
A_FILM_REF = "movie:tmdb:603"
A_SERIES_REF = "series:tmdb:1399"


def an_episode_ref(number):
    return f"episode:tvdb:325464{number}"


# The media server's own ids, still used by the library road below.
A_FILM_FILE = "1111222233334444aaaabbbbccccdddd"
A_SERIES_FILE = "5555666677778888aaaabbbbccccdddd"

# The zone is pinned: the same UTC evening is a different day in Denver and in Kiritimati.
AN_EVENING = "2026-08-20T20:30:00.0000000Z"
THE_NIGHT_AFTER = "2026-08-21T20:30:00.0000000Z"
THAT_DAY = "2026-08-20"
BEFORE_THAT_EVENING = datetime.timedelta(days=365)

A_SERIES = {"type": "Series", "name": "Game of Thrones", "provider_ids": {"Tmdb": "1399"}}


def no_tmdb(case):
    """Make any reach for TMDB fail: a swallowed timeout would read as "title not found"."""
    for reader in (
        "movies.services.TMDbConnector",
        "tv.services.catalogue.TMDbConnector",
        "moviebuff.catalogue_search.TMDbConnector",
    ):
        patcher = patch(reader, side_effect=AssertionError("a test reached for TMDB"))
        patcher.start()
        case.addCleanup(patcher.stop)


def an_event(event, item=None, *, account=THEIR_ACCOUNT, name="Reader", series=None):
    """Return a body shaped the way the plugin serialises one.

    The series travels inside the item: an episode's own name rarely resolves, the show's does.
    """
    item = dict(item or {})
    state = item.pop("state", {})
    if series is not None:
        item["series"] = series
    return json.dumps(
        {
            "version": 1,
            "event": event,
            "user_id": account,
            "user_name": name,
            "item": item,
            "state": state,
        }
    )


def a_film(*, tmdb="603", played=True, rating=None, seen=AN_EVENING, title="The Matrix"):
    return {
        "type": "Movie",
        "name": title,
        "year": 1999,
        # Provider names are capitalised by the media server and lowercased on the way in.
        "provider_ids": {"Tmdb": tmdb} if tmdb else {},
        "state": {
            "played": played,
            "favourite": False,
            "rating": rating,
            "played_at": seen,
        },
    }


def a_series(*, played=True, seen=AN_EVENING):
    return {
        "type": "Series",
        "name": "Game of Thrones",
        "year": 2011,
        "provider_ids": {"Tmdb": "1399"},
        "state": {"played": played, "favourite": False, "played_at": seen},
    }


def an_episode(*, number=1, season=1, title="Winter Is Coming", seen=AN_EVENING):
    return {
        "type": "Episode",
        "name": title,
        "season": season,
        "episode": number,
        # An episode's own numbers, in an id space of its own: read as a series id they hit an
        # unrelated show.
        "provider_ids": {"Tvdb": f"325464{number}"},
        "state": {"played": True, "favourite": False, "rating": None, "played_at": seen},
    }


@override_settings(TIME_ZONE="Europe/Paris")
class IngestTestCase(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user("member", password="pass-for-tests")
        self.connection = MediaServerConnection.objects.create(
            user=self.user, remote_user_id=THEIR_ACCOUNT, remote_user_name="Reader"
        )
        self.movie = Movie.objects.create(tmdb_id=603, title="The Matrix", last_updated=1)
        no_tmdb(self)

    def arrive(self, body):
        return ingest.process(InboxEvent.objects.create(connection=self.connection, body=body))

    def viewings(self):
        return Watched.objects.filter(user=self.user, movie=self.movie)


class PairingTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user("member", password="pass-for-tests")

    def setUp(self):
        self.connection = MediaServerConnection.objects.create(user=self.user)
        self.movie = Movie.objects.create(tmdb_id=603, title="The Matrix", last_updated=1)
        no_tmdb(self)

    def arrive(self, body):
        return ingest.process(InboxEvent.objects.create(connection=self.connection, body=body))

    def test_the_first_event_settles_whose_account_this_is(self):
        event = self.arrive(an_event("watched", a_film()))

        self.connection.refresh_from_db()
        self.assertEqual(self.connection.remote_user_id, THEIR_ACCOUNT)
        self.assertEqual(self.connection.remote_user_name, "Reader")
        self.assertEqual(event.status, InboxEvent.PROCESSED)

    def test_an_event_naming_another_account_is_refused_once_this_one_is_paired(self):
        # A household shares one media server: without pairing, a flatmate's evening lands on this
        # diary.
        self.arrive(an_event("watched", a_film()))
        Watched.objects.all().delete()

        event = self.arrive(an_event("watched", a_film(), account=SOMEBODY_ELSE, name="Flatmate"))

        self.assertEqual(event.status, InboxEvent.IGNORED)
        self.assertIn("Flatmate", event.outcome)
        self.assertFalse(Watched.objects.exists())
        self.connection.refresh_from_db()
        self.assertEqual(self.connection.remote_user_id, THEIR_ACCOUNT)


class ScrobbleTests(IngestTestCase):
    def test_a_scrobble_of_a_film_this_catalogue_holds_is_logged_once(self):
        event = self.arrive(an_event("watched", a_film()))

        self.assertEqual(event.status, InboxEvent.PROCESSED)
        entry = self.viewings().get()
        self.assertEqual(entry.source, SOURCE_JELLYFIN)
        # The item and the day: a replay lands on this row, a rewatch next month gets its own.
        self.assertEqual(entry.source_ref, f"{A_FILM_REF}:{THAT_DAY}")

    def test_a_film_nothing_read_whole_is_read_before_it_is_logged(self):
        Movie.objects.filter(pk=self.movie.pk).update(last_updated=None)
        tmdb = Mock()
        tmdb.get_movie_details.return_value = {"runtime": 136, "genres": [{"name": "Action"}]}

        with patch("movies.services.TMDbConnector", return_value=tmdb):
            self.arrive(an_event("watched", a_film()))

        self.movie.refresh_from_db()
        self.assertEqual((self.movie.runtime, self.movie.genres), ("136", ["Action"]))
        self.assertEqual(self.viewings().count(), 1)

    def test_a_film_played_long_ago_is_published_without_sending(self):
        self.arrive(an_event("watched", a_film(seen=AN_EVENING)))

        self.assertTrue(self.viewings().get().activity.backfilled)

    def test_a_film_played_this_evening_is_sent(self):
        tonight = timezone.now() - datetime.timedelta(hours=1)
        self.arrive(
            an_event("watched", a_film(seen=tonight.strftime("%Y-%m-%dT%H:%M:%S.0000000Z")))
        )

        self.assertFalse(self.viewings().get().activity.backfilled)

    def test_a_viewing_it_logs_is_for_whoever_the_member_s_default_is_for(self):
        profile = self.user.userprofile
        profile.default_visibility = "followers"
        profile.save()

        self.arrive(an_event("watched", a_film()))

        self.assertEqual(self.viewings().get().visibility, "followers")

    def test_reading_one_event_twice_writes_one_viewing(self):
        stored = InboxEvent.objects.create(
            connection=self.connection, body=an_event("watched", a_film())
        )

        ingest.process(stored)
        ingest.process(stored)

        self.assertEqual(self.viewings().count(), 1)

    def test_the_same_evening_sent_twice_is_one_viewing(self):
        # A media server redelivers what looks failed: the constraint answers for the second row.
        self.arrive(an_event("watched", a_film()))
        second = self.arrive(an_event("watched", a_film()))

        self.assertEqual(self.viewings().count(), 1)
        self.assertEqual(second.status, InboxEvent.IGNORED)

    def test_the_same_film_watched_on_another_day_waits_as_a_rewatch(self):
        self.arrive(an_event("watched", a_film()))
        again = self.arrive(an_event("watched", a_film(seen=THE_NIGHT_AFTER)))

        self.assertEqual(self.viewings().count(), 1)
        self.assertEqual((again.status, again.held), (InboxEvent.UNRESOLVED, Held.REWATCH))

    def test_a_scrobble_takes_the_film_off_the_watchlist(self):
        entry = shelve_movie(self.user, self.movie)
        Watchlist.objects.filter(pk=entry.pk).update(
            added_date=timezone.now() - BEFORE_THAT_EVENING
        )

        self.arrive(an_event("watched", a_film()))

        self.assertFalse(Watchlist.objects.live().filter(user=self.user).exists())

    def test_viewings_switched_off_write_nothing_and_say_so(self):
        self.connection.record_plays = False
        self.connection.save(update_fields=["record_plays"])

        event = self.arrive(an_event("watched", a_film()))

        self.assertEqual(event.status, InboxEvent.IGNORED)
        self.assertIn("switched off", event.outcome)
        self.assertFalse(self.viewings().exists())


class PassedOverTests(IngestTestCase):
    def test_starring_something_is_read_and_passed_over_rather_than_acted_on(self):
        # The plugin sends stars and this catalogue has no shelf for them: the row must say so.
        event = self.arrive(an_event("marked", a_film()))

        self.assertEqual(event.status, InboxEvent.IGNORED)
        self.assertFalse(self.viewings().exists())

    def test_a_verb_this_server_has_never_heard_of_is_ignored_too(self):
        # A plugin newer than this server sends an unknown verb: the event still gets a row.
        event = self.arrive(an_event("something_new", a_film()))

        self.assertEqual(event.status, InboxEvent.IGNORED)
        self.assertFalse(self.viewings().exists())


class EpisodeTests(IngestTestCase):
    def setUp(self):
        super().setUp()
        self.show = TvShow.objects.create(tmdb_id=1399, title="Game of Thrones")
        # Two episodes and a matching count, so nothing looks for a season TMDB would have to answer
        # for.
        self.season = TvSeason.objects.create(
            show=self.show, season_number=1, episode_count=2, translations={}, credits_read=True
        )
        self.first = TvEpisode.objects.create(season=self.season, episode_number=1)
        self.second = TvEpisode.objects.create(season=self.season, episode_number=2)

    def test_an_episode_played_long_ago_is_published_without_sending(self):
        self.arrive(an_event("watched", an_episode(seen=AN_EVENING), series=A_SERIES))

        tick = TvWatch.objects.get(user=self.user, episode=self.first)
        self.assertIsNone(tick.session)
        self.assertTrue(tick.activity.backfilled)

    @override_settings(ACTIVITYPUB_ENABLED=True, ACTIVITYPUB_DOMAIN="https://example.com")
    def test_episodes_marked_then_unmarked_at_once_leave_no_post_behind(self):
        self.together("marked_watched", (1, 2))
        self.assertEqual(FediActivity.objects.filter(actor__user=self.user).count(), 1)

        with self.captureOnCommitCallbacks(execute=True):
            self.together("marked_unwatched", (1, 2))

        self.assertFalse(TvWatch.objects.filter(user=self.user).exists())
        self.assertEqual(FediActivity.objects.get(actor__user=self.user).type, "Delete")

    def together(self, verb, numbers, seen=AN_EVENING):
        events = [
            InboxEvent.objects.create(
                connection=self.connection,
                body=an_event(verb, an_episode(number=number, seen=seen), series=A_SERIES),
            )
            for number in numbers
        ]
        ingest.process(events[0])
        return [InboxEvent.objects.get(pk=event.pk) for event in events]

    def test_an_episode_scrobble_is_logged_with_where_it_came_from(self):
        event = self.arrive(an_event("watched", an_episode(), series=A_SERIES))

        self.assertEqual(event.status, InboxEvent.PROCESSED)
        tick = TvWatch.objects.get(user=self.user, episode=self.first)
        self.assertEqual(tick.source, SOURCE_JELLYFIN)
        self.assertEqual(tick.source_ref, f"{an_episode_ref(1)}:{THAT_DAY}")

    def test_an_episode_scrobble_takes_the_series_off_the_watchlist(self):
        entry = set_watchlist(self.user, self.show)
        TvWatchlist.objects.filter(pk=entry.pk).update(
            added_date=timezone.now() - BEFORE_THAT_EVENING
        )

        self.arrive(an_event("watched", an_episode(), series=A_SERIES))

        self.assertFalse(TvWatchlist.objects.live().filter(user=self.user).exists())

    def test_tonight_s_episode_takes_the_series_off_the_watchlist(self):
        set_watchlist(self.user, self.show)

        self.arrive(
            an_event("watched", an_episode(seen=timezone.now().isoformat()), series=A_SERIES)
        )

        self.assertFalse(TvWatchlist.objects.live().filter(user=self.user).exists())

    def test_two_episodes_in_one_sitting_join_the_same_run(self):
        # Through quick_watch: a run raises one note, so a binge is one post, not twelve.
        tonight = timezone.now().isoformat()
        self.arrive(an_event("watched", an_episode(seen=tonight), series=A_SERIES))
        self.arrive(
            an_event(
                "watched",
                an_episode(number=2, title="The Kingsroad", seen=tonight),
                series=A_SERIES,
            )
        )

        ticks = TvWatch.objects.filter(user=self.user, episode__isnull=False)
        self.assertEqual(ticks.count(), 2)
        runs = {tick.session_id for tick in ticks}
        self.assertEqual(len(runs), 1)
        self.assertNotIn(None, runs)


class SeriesTakeBackTests(IngestTestCase):
    def setUp(self):
        super().setUp()
        self.show = TvShow.objects.create(tmdb_id=1399, title="Game of Thrones")
        self.season = TvSeason.objects.create(
            show=self.show, season_number=1, episode_count=2, translations={}, credits_read=True
        )
        self.first = TvEpisode.objects.create(season=self.season, episode_number=1)
        self.second = TvEpisode.objects.create(season=self.season, episode_number=2)

    def ticks(self):
        return TvWatch.objects.filter(user=self.user, episode__isnull=False)

    def test_a_mark_on_a_series_names_itself_on_every_episode_it_carries_down(self):
        # The history must not say "logged here" about media-server rows; the take-back finds only
        # what says so.
        self.arrive(an_event("marked_watched", a_series()))

        self.assertEqual(self.ticks().count(), 2)
        self.assertEqual({tick.source for tick in self.ticks()}, {SOURCE_JELLYFIN})

    def test_an_unmark_sweeps_the_episodes_it_ticked_even_beside_a_viewing_of_the_members(self):
        # Their own viewing keeps the retraction off the wholesale path: the swept episodes must not
        # stay ticked.
        self.arrive(an_event("marked_watched", a_series()))
        by_hand = TvWatch.objects.create(
            user=self.user, show=self.show, watched_date=timezone.now(), source=SOURCE_MANUAL
        )

        event = self.arrive(an_event("marked_unwatched", a_series(played=False)))

        self.assertEqual(event.status, InboxEvent.PROCESSED)
        self.assertFalse(self.ticks().exists())
        standing = TvWatch.objects.filter(user=self.user, show=self.show).get()
        self.assertEqual(standing.pk, by_hand.pk)

    def test_an_unmark_of_one_episode_takes_back_that_tick_and_nothing_else(self):
        # An episode holds no standing of its own: clearing one is an error, not a no-op.
        self.arrive(an_event("watched", an_episode(), series=A_SERIES))

        event = self.arrive(an_event("marked_unwatched", an_episode(), series=A_SERIES))

        self.assertEqual(event.status, InboxEvent.PROCESSED)
        self.assertFalse(self.ticks().exists())

    def test_an_unmark_leaves_an_episode_reported_in_its_own_right_alone(self):
        # Scrobbles accumulate under a series with a reference each; unmarking the series must not
        # erase them.
        self.arrive(an_event("watched", an_episode(), series=A_SERIES))
        self.arrive(an_event("marked_watched", a_series()))

        event = self.arrive(an_event("marked_unwatched", a_series(played=False)))

        self.assertEqual(event.status, InboxEvent.PROCESSED)
        self.assertEqual([tick.episode_id for tick in self.ticks()], [self.first.pk])

    def test_an_unmark_leaves_an_episode_the_member_ticked_themselves_alone(self):
        self.arrive(an_event("marked_watched", a_series()))
        TvWatch.objects.filter(user=self.user, episode=self.first).update(source=SOURCE_MANUAL)

        self.arrive(an_event("marked_unwatched", a_series(played=False)))

        # Nothing of the member's is swept, whatever a file on their disk says.
        self.assertEqual([tick.episode_id for tick in self.ticks()], [self.first.pk])


class TakeBackTests(IngestTestCase):
    """An unmark on a media server, which is about a file and not about a member's history."""

    def setUp(self):
        super().setUp()
        self.arrive(an_event("watched", a_film()))

    def test_an_unmark_takes_back_what_this_connection_wrote(self):
        event = self.arrive(an_event("marked_unwatched", a_film(played=False)))

        self.assertEqual(event.status, InboxEvent.PROCESSED)
        self.assertFalse(self.viewings().exists())

    def test_an_unmark_is_remembered_as_a_viewing_taken_back(self):
        self.arrive(an_event("marked_unwatched", a_film(played=False)))

        self.assertEqual(
            list(WatchedRemoval.objects.filter(user=self.user).values_list("movie", "source")),
            [(self.movie.pk, SOURCE_JELLYFIN)],
        )

    def test_an_unmark_leaves_a_viewing_the_member_logged_by_hand_standing(self):
        # An unmark on somebody's disk is not them taking back an evening: it must never reach one.
        by_hand = Watched.objects.create(
            user=self.user,
            movie=self.movie,
            watched_date=timezone.now(),
            rating=4.5,
            source=SOURCE_MANUAL,
        )

        event = self.arrive(an_event("marked_unwatched", a_film(played=False)))

        self.assertEqual(event.status, InboxEvent.PROCESSED)
        standing = self.viewings().get()
        self.assertEqual(standing.pk, by_hand.pk)
        self.assertEqual(standing.rating, 4.5)

    def test_a_mark_arriving_after_a_take_back_says_what_actually_happened(self):
        # The reference names one item on one day: a same-day re-mark is refused like a replay, so
        # the retraction stands.
        remove_viewing(self.viewings().get())

        event = self.arrive(an_event("marked_watched", a_film()))

        self.assertEqual((event.status, event.held), (InboxEvent.UNRESOLVED, Held.TAKEN_BACK))
        self.assertFalse(self.viewings().exists())

    def test_an_unmark_of_something_this_connection_never_wrote_changes_nothing(self):
        Watched.objects.filter(source=SOURCE_JELLYFIN).delete()
        by_hand = Watched.objects.create(
            user=self.user, movie=self.movie, watched_date=timezone.now(), source=SOURCE_MANUAL
        )

        event = self.arrive(an_event("marked_unwatched", a_film(played=False)))

        self.assertEqual(event.status, InboxEvent.IGNORED)
        self.assertEqual(self.viewings().get().pk, by_hand.pk)


class ReferenceTests(IngestTestCase):
    """The name a viewing is written under, which is what a replay lands on."""

    def test_a_mark_carrying_no_moment_is_dated_by_when_it_arrived(self):
        # A mark on something never played has no time: dating it by the worker's clock would split
        # an evening at midnight.
        yesterday = timezone.now() - datetime.timedelta(days=1)
        event = InboxEvent.objects.create(
            connection=self.connection, body=an_event("marked_watched", a_film(seen=None))
        )
        InboxEvent.objects.filter(pk=event.pk).update(created_at=yesterday)
        event.refresh_from_db()

        ingest.process(event)

        self.assertEqual(
            self.viewings().get().source_ref,
            f"{A_FILM_REF}:{timezone.localdate(yesterday).isoformat()}",
        )


class UnresolvedTests(IngestTestCase):
    def test_a_film_with_no_numbers_on_it_is_left_for_the_member_to_read(self):
        # Its own state, not a failure: the member can act, so the row names the title.
        with patch("connections.preparing.catalogue_search.find", return_value=Found()):
            event = self.arrive(
                an_event("watched", a_film(tmdb=None, title="A Film Nobody Numbered"))
            )

        self.assertEqual(event.status, InboxEvent.UNRESOLVED)
        self.assertIn("A Film Nobody Numbered", event.summary)
        self.assertIn("1999", event.summary)
        self.assertFalse(Watched.objects.exists())


class QueueOpenedTests(IngestTestCase):
    def setUp(self):
        super().setUp()
        patcher = patch("connections.preparing.catalogue_search.find", return_value=Found())
        patcher.start()
        self.addCleanup(patcher.stop)

    def unknown(self, title, event="watched"):
        return self.arrive(an_event(event, a_film(tmdb=None, title=title)))

    def told(self):
        return Notification.objects.filter(recipient=self.user, kind=Notification.UNPLACED)

    def test_the_first_title_to_wait_tells_the_member_where_to_sort_it(self):
        self.unknown("A Film Nobody Numbered")

        row = self.told().get()
        self.assertEqual(row.subject_url, reverse("unplaced_list"))
        self.assertEqual(row.subject_text, "Jellyfin")

    def test_more_while_the_list_is_open_tell_nothing_more(self):
        self.unknown("One")
        self.unknown("Two")

        self.assertEqual(self.told().count(), 1)

    def test_the_list_emptied_and_filled_again_tells_again(self):
        first = self.unknown("One")
        InboxEvent.objects.filter(pk=first.pk).update(status=InboxEvent.IGNORED)

        self.unknown("Two")

        self.assertEqual(self.told().count(), 2)

    def test_what_nobody_is_asked_about_tells_nothing(self):
        self.unknown("Only Rated", event="rated")

        self.assertFalse(self.told().exists())

    def test_what_nobody_is_asked_about_does_not_keep_the_list_from_opening(self):
        self.unknown("Only Rated", event="rated")

        self.unknown("Watched")

        self.assertEqual(self.told().count(), 1)


class GradeTests(IngestTestCase):
    def setUp(self):
        super().setUp()
        self.arrive(an_event("watched", a_film()))

    def test_a_rating_fills_in_a_viewing_that_carried_none(self):
        event = self.arrive(an_event("rated", a_film(rating=8.0)))

        self.assertEqual(event.status, InboxEvent.PROCESSED)
        self.assertEqual(self.viewings().get().rating, 4.0)

    def test_a_rating_never_replaces_the_grade_a_member_gave_here(self):
        # What somebody typed here outranks a media server: whoever had the remote could have
        # pressed it.
        entry = self.viewings().get()
        entry.rating = 5.0
        entry.save(update_fields=["rating"])

        event = self.arrive(an_event("rated", a_film(rating=2.0)))

        self.assertEqual(event.status, InboxEvent.IGNORED)
        self.assertEqual(self.viewings().get().rating, 5.0)

    def test_a_like_leaves_the_viewing_ungraded(self):
        # Jellyfin Enhanced puts a requested title on its watchlist with a like, kept as 10.
        event = self.arrive(an_event("rated", a_film(rating=10.0)))

        self.assertEqual(event.status, InboxEvent.IGNORED)
        self.assertIn("not a grade", event.outcome)
        self.assertIsNone(self.viewings().get().rating)


class BackfillTests(TestCase):
    """The one-shot pull, the only half that calls out; the import pipeline files the result."""

    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user("member", password="pass-for-tests")

    def setUp(self):
        self.connection = MediaServerConnection.objects.create(user=self.user)
        no_tmdb(self)

    def a_film(self, item_id, name, **user_data):
        return {
            "Id": item_id,
            "Name": name,
            "Type": "Movie",
            "ProductionYear": 1999,
            "ProviderIds": {"Tmdb": "603"},
            "UserData": {"Played": False, "IsFavorite": False, **user_data},
        }

    def pull(self):
        library = [
            self.a_film(A_FILM_FILE, "The Matrix", Played=True),
            self.a_film(A_SERIES_FILE, "Heat", IsFavorite=True),
        ]
        services.arm_backfill(
            self.connection, base_url="https://jellyfin.example.org", token="a-key"
        )
        with patch("connections.services.JellyfinConnector") as connector:
            server = connector.return_value
            server.whoami.return_value = {"Id": THEIR_ACCOUNT}
            server.library.return_value = library
            return services.pull(self.connection)

    def shelves(self, job):
        return {item.title: item.shelf for item in job.items.all()}

    def test_a_library_arrives_as_an_import_to_be_reviewed(self):
        job = self.pull()

        self.assertEqual(job.user, self.user)
        self.assertEqual(job.source, "jellyfin")
        # A star is the nearest thing to an intention: it lands on the watchlist.
        self.assertEqual(self.shelves(job), {"The Matrix": "watched", "Heat": "watchlist"})

    def test_a_member_who_switched_favourites_off_brings_none_across(self):
        # Struck off the library before the reader, which also reads files saved from a browser.
        self.connection.record_favourites = False
        self.connection.save(update_fields=["record_favourites"])

        job = self.pull()

        self.assertEqual(self.shelves(job), {"The Matrix": "watched"})
