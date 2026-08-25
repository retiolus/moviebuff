"""Reading one stored event, and deciding what it means for a member's diary.

This is where every judgement about a media server's word is made, and each of
them is a rule somebody could reasonably have written the other way round. Whose
account on the far side this connection speaks for is settled by the first event
and never again, because one media server serves a household and a hook URL
proves nothing about which of them pressed play. A scrobble always means watched
and a stop almost never does. An event this server does not act on is passed over
with a sentence rather than in silence, since a member who ticked every box their
plugin offers has to be able to read why nothing happened. And a title nothing
here answers to is its own state, neither a success nor a failure, because it is
the one outcome a member can actually do something about.

The two invariants underneath all of it are idempotence and ownership of the
record. Media servers replay hooks they believe failed, so the same evening
arriving three times is one viewing — pinned here from both directions, the row
read twice and the body sent twice. And what a member typed here outranks what
somebody's living room says about them: a grade already given stands, and a
viewing logged by hand is never taken back by an unmark on a file.

Nothing below crosses the network. TMDB is made to fail loudly rather than
quietly leave this machine, so a path that started reaching for it would break a
test instead of a build.
"""

import datetime
import json
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.utils import timezone

from connections import ingest, services
from connections.models import InboxEvent, MediaServerConnection
from connectors.jellyfin_payload import (
    MARK_UNPLAYED,
    PAUSE,
    PLAY,
    PROGRESS,
    SCROBBLE,
)
from moviebuff.viewings import SOURCE_JELLYFIN, SOURCE_MANUAL
from movies.models import Movie, Watched
from tv.models import TvEpisode, TvSeason, TvShow, TvWatch

THEIR_ACCOUNT = "b3e1f0a24c5d4e6f8091a2b3c4d5e6f7"
SOMEBODY_ELSE = "0f9e8d7c6b5a4938271605f4e3d2c1b0"

# The far side's own name for a file, which is half of the reference every mark
# written from here carries. Thirty-two hex characters, as the plugin writes a
# guid: no dashes, and case nobody promises.
A_FILM_FILE = "1111222233334444aaaabbbbccccdddd"
FIRST_EPISODE_FILE = "99998888777766665555444433332221"
SECOND_EPISODE_FILE = "99998888777766665555444433332222"
A_SERIES_FILE = "5555666677778888aaaabbbbccccdddd"

# The day a viewing is filed under is the member's own, worked out from an instant
# a media server states in UTC. Which day that is therefore depends on where this
# server thinks it is, so the zone is pinned below rather than left to whatever
# the environment says: an evening stamp is the previous day in Denver and the
# next one in Kiritimati, and a constant written here can only mean one of them.
AN_EVENING = "2026-08-20T20:30:00.0000000Z"
THE_NIGHT_AFTER = "2026-08-21T20:30:00.0000000Z"
THAT_DAY = "2026-08-20"

A_SERIES = {"Name": "Game of Thrones", "ProviderIds": {"Tmdb": "1399"}}


def no_tmdb(case):
    """Make any reach for TMDB fail the test rather than leave the machine.

    There is no key in this checkout and there is no network in a test, so a
    connector that was quietly built would time out and be swallowed by the
    ``except`` guarding it — turning a path that went looking for a title into a
    title that simply was not found. Raising instead keeps the two apart.
    """
    for reader in ("movies.services.TMDbConnector", "tv.services.TMDbConnector"):
        patcher = patch(reader, side_effect=AssertionError("a test reached for TMDB"))
        patcher.start()
        case.addCleanup(patcher.stop)


def an_event(event, item=None, *, account=THEIR_ACCOUNT, name="Reader", series=None):
    """Return a body shaped the way the plugin serialises one."""
    payload = {"Event": event, "User": {"Id": account, "Name": name}, "Item": item}
    if series is not None:
        payload["Series"] = series
    return json.dumps(payload)


def a_film(*, tmdb="603", played=True, rating=None, seen=AN_EVENING, title="The Matrix"):
    return {
        "Id": A_FILM_FILE,
        "Name": title,
        "Type": "Movie",
        "ProductionYear": 1999,
        # Capitalised the way one server writes it and lowercased on the way in;
        # a plugin that wrote the field itself spells it another way again.
        "ProviderIds": {"Tmdb": tmdb} if tmdb else {},
        "UserData": {
            "Played": played,
            "IsFavorite": False,
            "Rating": rating,
            "PlayCount": 1,
            "LastPlayedDate": seen,
        },
    }


def a_series(*, played=True, seen=AN_EVENING):
    """A whole series as the item, which is what marking one on a media server sends."""
    return {
        "Id": A_SERIES_FILE,
        "Name": "Game of Thrones",
        "Type": "Series",
        "ProductionYear": 2011,
        "ProviderIds": {"Tmdb": "1399"},
        "UserData": {"Played": played, "IsFavorite": False, "LastPlayedDate": seen},
    }


def an_episode(item_id, *, number=1, season=1, title="Winter Is Coming", seen=AN_EVENING):
    return {
        "Id": item_id,
        "Name": title,
        "Type": "Episode",
        "SeriesName": "Game of Thrones",
        "ParentIndexNumber": season,
        "IndexNumber": number,
        # An episode's own numbers, in an id space of its own. Read as a series
        # id this would land on an unrelated show, which is why the series beside
        # it is what resolves anything.
        "ProviderIds": {"Tvdb": "3254641"},
        "UserData": {"Played": True, "IsFavorite": False, "Rating": None, "LastPlayedDate": seen},
    }


@override_settings(TIME_ZONE="Europe/Paris")
class IngestTestCase(TestCase):
    """A member whose connection has already paired, and the film it knows about."""

    def setUp(self):
        self.user = get_user_model().objects.create_user("member", password="pass-for-tests")
        self.connection = MediaServerConnection.objects.create(
            user=self.user, remote_user_id=THEIR_ACCOUNT, remote_user_name="Reader"
        )
        self.movie = Movie.objects.create(tmdb_id=603, title="The Matrix")
        no_tmdb(self)

    def arrive(self, body):
        """Store one event the way the hook does, then read it the way the worker does."""
        return ingest.process(InboxEvent.objects.create(connection=self.connection, body=body))

    def viewings(self):
        return Watched.objects.filter(user=self.user, movie=self.movie)


class PairingTests(TestCase):
    """Which account on the far side this connection speaks for."""

    def setUp(self):
        self.user = get_user_model().objects.create_user("member", password="pass-for-tests")
        self.connection = MediaServerConnection.objects.create(user=self.user)
        self.movie = Movie.objects.create(tmdb_id=603, title="The Matrix")
        no_tmdb(self)

    def arrive(self, body):
        return ingest.process(InboxEvent.objects.create(connection=self.connection, body=body))

    def test_the_first_event_settles_whose_account_this_is(self):
        event = self.arrive(an_event("Scrobble", a_film()))

        self.connection.refresh_from_db()
        self.assertEqual(self.connection.remote_user_id, THEIR_ACCOUNT)
        self.assertEqual(self.connection.remote_user_name, "Reader")
        self.assertEqual(event.status, InboxEvent.PROCESSED)

    def test_an_event_naming_another_account_is_refused_once_this_one_is_paired(self):
        # A household shares one media server and the admin of one is free to
        # forget the plugin's own per-user filter. Without this, a flatmate's
        # evening lands on somebody else's diary.
        self.arrive(an_event("Scrobble", a_film()))
        Watched.objects.all().delete()

        event = self.arrive(an_event("Scrobble", a_film(), account=SOMEBODY_ELSE, name="Flatmate"))

        self.assertEqual(event.status, InboxEvent.IGNORED)
        self.assertIn("Flatmate", event.outcome)
        self.assertFalse(Watched.objects.exists())
        self.connection.refresh_from_db()
        self.assertEqual(self.connection.remote_user_id, THEIR_ACCOUNT)


class ScrobbleTests(IngestTestCase):
    """The one verb that always means somebody watched something."""

    def test_a_scrobble_of_a_film_this_catalogue_holds_is_logged_once(self):
        event = self.arrive(an_event("Scrobble", a_film()))

        self.assertEqual(event.status, InboxEvent.PROCESSED)
        entry = self.viewings().get()
        self.assertEqual(entry.source, SOURCE_JELLYFIN)
        # The item and the day, which is what makes a replay land on this row and
        # a genuine rewatch next month get one of its own.
        self.assertEqual(entry.source_ref, f"{A_FILM_FILE}:{THAT_DAY}")

    def test_reading_one_event_twice_writes_one_viewing(self):
        stored = InboxEvent.objects.create(
            connection=self.connection, body=an_event("Scrobble", a_film())
        )

        ingest.process(stored)
        ingest.process(stored)

        self.assertEqual(self.viewings().count(), 1)

    def test_the_same_evening_sent_twice_is_one_viewing(self):
        # What a media server does whenever a delivery looks to it like it
        # failed. Two rows of this table, one body, and the constraint underneath
        # answers for the second.
        self.arrive(an_event("Scrobble", a_film()))
        second = self.arrive(an_event("Scrobble", a_film()))

        self.assertEqual(self.viewings().count(), 1)
        self.assertEqual(second.status, InboxEvent.IGNORED)

    def test_the_same_film_watched_on_another_day_is_another_viewing(self):
        self.arrive(an_event("Scrobble", a_film()))
        self.arrive(an_event("Scrobble", a_film(seen=THE_NIGHT_AFTER)))

        self.assertEqual(self.viewings().count(), 2)

    def test_viewings_switched_off_write_nothing_and_say_so(self):
        self.connection.record_plays = False
        self.connection.save(update_fields=["record_plays"])

        event = self.arrive(an_event("Scrobble", a_film()))

        self.assertEqual(event.status, InboxEvent.IGNORED)
        self.assertIn("switched off", event.outcome)
        self.assertFalse(self.viewings().exists())


class StopTests(IngestTestCase):
    """Playback ending, which is not the same fact as playback finishing."""

    def test_a_stop_that_says_the_film_was_played_is_logged(self):
        event = self.arrive(an_event("Stop", a_film(played=True)))

        self.assertEqual(event.status, InboxEvent.PROCESSED)
        self.assertEqual(self.viewings().count(), 1)

    def test_a_stop_that_says_nothing_of_the_kind_logs_nothing(self):
        # Somebody who gave up twenty minutes in has not watched anything, and a
        # stop carries no completion flag of its own — only the user data beside
        # it can say.
        event = self.arrive(an_event("Stop", a_film(played=False)))

        self.assertEqual(event.status, InboxEvent.IGNORED)
        self.assertFalse(self.viewings().exists())


class PassedOverTests(IngestTestCase):
    """Events this server does not act on, recorded as carefully as the ones it does."""

    def test_the_verbs_that_only_say_how_far_through_something_is_are_ignored(self):
        # Not a failure: nothing here records a position, and a member who ticked
        # every box in their plugin needs the row to say which verb it was rather
        # than to sit there looking broken.
        for verb, named in (("Play", PLAY), ("Pause", PAUSE), ("Progress", PROGRESS)):
            with self.subTest(verb=verb):
                event = self.arrive(an_event(verb, a_film()))

                self.assertEqual(event.status, InboxEvent.IGNORED)
                self.assertIn(named, event.outcome)
        self.assertFalse(self.viewings().exists())

    def test_a_verb_this_server_has_never_heard_of_is_ignored_too(self):
        # The plugin nobody maintains may gain a verb between two releases.
        event = self.arrive(an_event("SomethingNew", a_film()))

        self.assertEqual(event.status, InboxEvent.IGNORED)
        self.assertFalse(self.viewings().exists())


class EpisodeTests(IngestTestCase):
    """An evening of episodes, which has to arrive as an evening and not as a flood."""

    def setUp(self):
        super().setUp()
        self.show = TvShow.objects.create(tmdb_id=1399, title="Game of Thrones")
        # Two episodes and a count that matches them, so that nothing here goes
        # looking for a season TMDB would have to answer for.
        self.season = TvSeason.objects.create(show=self.show, season_number=1, episode_count=2)
        self.first = TvEpisode.objects.create(season=self.season, episode_number=1)
        self.second = TvEpisode.objects.create(season=self.season, episode_number=2)

    def test_an_episode_scrobble_is_logged_with_where_it_came_from(self):
        event = self.arrive(an_event("Scrobble", an_episode(FIRST_EPISODE_FILE), series=A_SERIES))

        self.assertEqual(event.status, InboxEvent.PROCESSED)
        tick = TvWatch.objects.get(user=self.user, episode=self.first)
        self.assertEqual(tick.source, SOURCE_JELLYFIN)
        self.assertEqual(tick.source_ref, f"{FIRST_EPISODE_FILE}:{THAT_DAY}")

    def test_two_episodes_in_one_sitting_join_the_same_run(self):
        # The reason these go through quick_watch rather than around it: a run
        # raises one note between all of its ticks, so a binge reaches everybody
        # else's server as an evening instead of as twelve posts.
        self.arrive(an_event("Scrobble", an_episode(FIRST_EPISODE_FILE), series=A_SERIES))
        self.arrive(
            an_event(
                "Scrobble",
                an_episode(SECOND_EPISODE_FILE, number=2, title="The Kingsroad"),
                series=A_SERIES,
            )
        )

        ticks = TvWatch.objects.filter(user=self.user, episode__isnull=False)
        self.assertEqual(ticks.count(), 2)
        runs = {tick.session_id for tick in ticks}
        self.assertEqual(len(runs), 1)
        self.assertNotIn(None, runs)


class SeriesTakeBackTests(IngestTestCase):
    """A whole series marked, and then unmarked, on a member's own server."""

    def setUp(self):
        super().setUp()
        self.show = TvShow.objects.create(tmdb_id=1399, title="Game of Thrones")
        self.season = TvSeason.objects.create(show=self.show, season_number=1, episode_count=2)
        self.first = TvEpisode.objects.create(season=self.season, episode_number=1)
        self.second = TvEpisode.objects.create(season=self.season, episode_number=2)

    def ticks(self):
        return TvWatch.objects.filter(user=self.user, episode__isnull=False)

    def test_a_mark_on_a_series_names_itself_on_every_episode_it_carries_down(self):
        # Two things rest on this. A history that said "logged here" about rows a
        # media server wrote would be lying to the member, and the take-back
        # below can only find what it wrote if what it wrote says so.
        self.arrive(an_event("MarkPlayed", a_series()))

        self.assertEqual(self.ticks().count(), 2)
        self.assertEqual({tick.source for tick in self.ticks()}, {SOURCE_JELLYFIN})

    def test_an_unmark_sweeps_the_episodes_it_ticked_even_beside_a_mark_of_the_members(self):
        # The case that used to survive: their own viewing keeps the retraction
        # off the wholesale path, and the episodes this connection swept in were
        # left ticked behind it — so the series went on reading as watched and
        # the connection could not take back what it had written.
        self.arrive(an_event("MarkPlayed", a_series()))
        by_hand = TvWatch.objects.create(
            user=self.user, show=self.show, watched_date=timezone.now(), source=SOURCE_MANUAL
        )

        event = self.arrive(an_event("MarkUnplayed", a_series(played=False)))

        self.assertEqual(event.status, InboxEvent.PROCESSED)
        self.assertFalse(self.ticks().exists())
        standing = TvWatch.objects.filter(user=self.user, show=self.show).get()
        self.assertEqual(standing.pk, by_hand.pk)

    def test_an_unmark_of_one_episode_takes_back_that_tick_and_nothing_else(self):
        # An episode holds no standing of its own — the count above it is the
        # whole of what it says — so there is none to clear here, and asking for
        # one is an error rather than a no-op.
        self.arrive(an_event("Scrobble", an_episode(FIRST_EPISODE_FILE), series=A_SERIES))

        event = self.arrive(
            an_event("MarkUnplayed", an_episode(FIRST_EPISODE_FILE), series=A_SERIES)
        )

        self.assertEqual(event.status, InboxEvent.PROCESSED)
        self.assertFalse(self.ticks().exists())

    def test_an_unmark_leaves_an_episode_reported_in_its_own_right_alone(self):
        # Months of ordinary scrobbles accumulate under a series, each carrying
        # this connection's name — and each carrying a reference of its own,
        # because each was one event about one file. A sweep names the mark above
        # it and leaves the episodes below unnamed, so the reference is what
        # tells the two apart. Unmarking the series once must not erase every
        # episode of it the member ever watched.
        self.arrive(an_event("Scrobble", an_episode(FIRST_EPISODE_FILE), series=A_SERIES))
        self.arrive(an_event("MarkPlayed", a_series()))

        event = self.arrive(an_event("MarkUnplayed", a_series(played=False)))

        self.assertEqual(event.status, InboxEvent.PROCESSED)
        self.assertEqual([tick.episode_id for tick in self.ticks()], [self.first.pk])

    def test_an_unmark_leaves_an_episode_the_member_ticked_themselves_alone(self):
        self.arrive(an_event("MarkPlayed", a_series()))
        TvWatch.objects.filter(user=self.user, episode=self.first).update(source=SOURCE_MANUAL)

        self.arrive(an_event("MarkUnplayed", a_series(played=False)))

        # Nothing of the member's is swept, whatever a file on their disk says.
        self.assertEqual([tick.episode_id for tick in self.ticks()], [self.first.pk])


class TakeBackTests(IngestTestCase):
    """An unmark on a media server, which is about a file and not about a member's history."""

    def setUp(self):
        super().setUp()
        self.arrive(an_event("Scrobble", a_film()))

    def test_an_unmark_takes_back_what_this_connection_wrote(self):
        event = self.arrive(an_event("MarkUnplayed", a_film(played=False)))

        self.assertEqual(event.status, InboxEvent.PROCESSED)
        self.assertFalse(self.viewings().exists())

    def test_an_unmark_leaves_a_viewing_the_member_logged_by_hand_standing(self):
        # The half that matters. An unmark on somebody's disk is not them taking
        # back an evening they wrote down here, and it must never reach one.
        by_hand = Watched.objects.create(
            user=self.user,
            movie=self.movie,
            watched_date=timezone.now(),
            rating=4.5,
            source=SOURCE_MANUAL,
        )

        event = self.arrive(an_event("MarkUnplayed", a_film(played=False)))

        self.assertEqual(event.status, InboxEvent.PROCESSED)
        standing = self.viewings().get()
        self.assertEqual(standing.pk, by_hand.pk)
        self.assertEqual(standing.rating, 4.5)

    def test_a_mark_arriving_after_a_take_back_says_what_actually_happened(self):
        # The reference names one item on one day, so a mark made again the same
        # day is refused by the same constraint that answers a replayed delivery.
        # Which of the two it was is not something the payload can say — so the
        # member's retraction stands, and what the panel must not do is tell them
        # the viewing was already recorded when their shelf does not hold it.
        entry = self.viewings().get()
        Watched.all_viewings.filter(pk=entry.pk).update(removed_at=timezone.now())

        event = self.arrive(an_event("MarkPlayed", a_film()))

        self.assertEqual(event.status, InboxEvent.IGNORED)
        self.assertIn("took that viewing back", event.outcome)
        self.assertFalse(self.viewings().exists())

    def test_an_unmark_of_something_this_connection_never_wrote_changes_nothing(self):
        Watched.objects.filter(source=SOURCE_JELLYFIN).delete()
        by_hand = Watched.objects.create(
            user=self.user, movie=self.movie, watched_date=timezone.now(), source=SOURCE_MANUAL
        )

        event = self.arrive(an_event(MARK_UNPLAYED, a_film(played=False)))

        self.assertEqual(event.status, InboxEvent.IGNORED)
        self.assertEqual(self.viewings().get().pk, by_hand.pk)


class ReferenceTests(IngestTestCase):
    """The name a viewing is written under, which is what a replay lands on."""

    def test_a_mark_carrying_no_moment_is_dated_by_when_it_arrived(self):
        # A mark made on something never played carries no time at all. Dated by
        # the clock at the moment a worker got round to it, a queue that drained
        # across midnight would write two viewings for one evening — and the same
        # event read again would be filed under a different day each time.
        yesterday = timezone.now() - datetime.timedelta(days=1)
        event = InboxEvent.objects.create(
            connection=self.connection, body=an_event("MarkPlayed", a_film(seen=None))
        )
        InboxEvent.objects.filter(pk=event.pk).update(created_at=yesterday)
        event.refresh_from_db()

        ingest.process(event)

        self.assertEqual(
            self.viewings().get().source_ref,
            f"{A_FILM_FILE}:{timezone.localdate(yesterday).isoformat()}",
        )


class UnresolvedTests(IngestTestCase):
    """A title understood perfectly and answering to nothing in this catalogue."""

    def test_a_film_with_no_numbers_on_it_is_left_for_the_member_to_read(self):
        # Its own state rather than a failure, because it is the one outcome a
        # member can act on — and the row has to name the title, or there is
        # nothing in the panel to act on it by.
        event = self.arrive(an_event(SCROBBLE, a_film(tmdb=None, title="A Film Nobody Numbered")))

        self.assertEqual(event.status, InboxEvent.UNRESOLVED)
        self.assertIn("A Film Nobody Numbered", event.summary)
        self.assertIn("1999", event.summary)
        self.assertFalse(Watched.objects.exists())


class GradeTests(IngestTestCase):
    """A rating out of ten becoming one out of five, and never overwriting one."""

    def setUp(self):
        super().setUp()
        self.arrive(an_event("Scrobble", a_film()))

    def test_a_rating_fills_in_a_viewing_that_carried_none(self):
        event = self.arrive(an_event("Rate", a_film(rating=8.0)))

        self.assertEqual(event.status, InboxEvent.PROCESSED)
        self.assertEqual(self.viewings().get().rating, 4.0)

    def test_a_rating_never_replaces_the_grade_a_member_gave_here(self):
        # What somebody typed on this server outranks what another one says about
        # them, and a media server is not even a person: whoever had the remote
        # could have pressed it.
        entry = self.viewings().get()
        entry.rating = 5.0
        entry.save(update_fields=["rating"])

        event = self.arrive(an_event("Rate", a_film(rating=2.0)))

        self.assertEqual(event.status, InboxEvent.IGNORED)
        self.assertEqual(self.viewings().get().rating, 5.0)


class BackfillTests(TestCase):
    """The one-shot pull, which is the only half of this that ever calls out.

    What comes back is not written to anybody's account: it is wrapped exactly as
    the server itself answers and handed to the import pipeline, so it is read,
    matched and reviewed by the code that already does all three. The one thing
    settled on the way through is the switch the live half can never honour —
    Jellyfin says nothing at all when a member stars something, so a favourite
    exists in a library and nowhere else.
    """

    def setUp(self):
        self.user = get_user_model().objects.create_user("member", password="pass-for-tests")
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
        # A star is the nearest thing a media server keeps to an intention, so it
        # is the watchlist it lands on; played is the whole of what it records
        # about having seen something.
        self.assertEqual(self.shelves(job), {"The Matrix": "watched", "Heat": "watchlist"})

    def test_a_member_who_switched_favourites_off_brings_none_across(self):
        # The switch that can only ever mean anything here. Struck off the
        # library before it is read, because the reader is the same one that
        # reads a file somebody saved out of their own browser and has no
        # business knowing which of the two roads it is on.
        self.connection.record_favourites = False
        self.connection.save(update_fields=["record_favourites"])

        job = self.pull()

        self.assertEqual(self.shelves(job), {"The Matrix": "watched"})
