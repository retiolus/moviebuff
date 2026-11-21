"""A member saying what a title on their server is, kept for its later events, and what follows.

A confirmation is one post, closed from the start: tonight's evening never takes last month's.
"""

from __future__ import annotations

from dataclasses import dataclass

from django.db import IntegrityError, transaction
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from connectors.plugin_payload import EPISODE_ITEM, RATE, Watch, read
from moviebuff.viewing_dates import Precision
from moviebuff.viewings import BeforeTheFirst, Held, NotOutYet, before_the_first, same_day_as
from moviebuff.visibility import default_for
from movies.models import PROVIDER_TMDB as FILM_TMDB
from movies.models import Movie, Watched
from movies.selectors import resolve_movie
from movies.services import catalogue_movie
from tv.models import TvEpisode, TvSeason, TvShow, TvWatch, TvWatchSession
from tv.numbering import episode_on_tmdb
from tv.services.catalogue import TmdbUnreachable, ensure_show
from tv.services.completion import carry_completion_up
from tv.services.progress import recompute_progress, take_back_giving_up
from tv.services.publishing import watches_rewritten
from tv.services.runs import settle_watch_session
from tv.services.viewings import has_aired

from .entries import GRADE, WATCH, subject_of, together
from .gestures import (
    Done,
    act,
    grade,
    log_play,
    moment_of,
    reference,
    rewatch_whole,
    whole_of,
    why_held,
)
from .gestures import (
    held as held_back,
)
from .known_services import source_of
from .models import InboxEvent, MediaServerConnection, TitleLink
from .preparing import open_what_a_suggestion_reads
from .unplaced import (
    Item,
    held_items,
    item_key,
    named_by_link,
    season_key,
    series_key,
    series_link_key,
    show_of,
)


class Refused(Exception):
    """What was asked cannot be done, and the sentence says why."""


# --- What later events read ---------------------------------------------------


@dataclass(frozen=True)
class Said:
    """What a member's links say about an event.

    ``answers`` with no ``subject`` is a whole-season link with no such episode.
    Falling back on TMDB's own numbering there would log a different series' worth
    of numbers: having said this season is numbered another way, the member gets
    asked about what that does not cover.
    """

    answers: bool = False
    subject: object = None


def what_was_said(connection: MediaServerConnection, watch: Watch) -> Said:
    """Return what the member said this event's title is."""
    key = item_key(watch)
    if key is None:
        return Said()
    link = (
        TitleLink.objects.filter(connection=connection, key=key)
        .select_related("movie", "episode")
        .first()
    )
    if link is not None:
        return Said(answers=True, subject=link.movie or link.episode)
    if watch.item_kind != EPISODE_ITEM:
        return Said()
    whole = (
        TitleLink.objects.filter(
            connection=connection, key=season_key(series_key(watch), watch.season_number)
        )
        .select_related("season__show")
        .first()
    )
    if whole is None:
        return Said()
    episode = episode_on_tmdb(
        show=whole.season.show,
        season_number=whole.season.season_number,
        episode_number=watch.episode_number + whole.offset,
    )
    return Said(answers=True, subject=episode if episode and has_aired(episode) else None)


def written_for(user, watch: Watch, source: str):
    """Return what this connection already wrote for a title, and the event as it found it.

    For a take-back, which is about that viewing and not about what the numbers mean
    today: a link made or changed since must not send it looking somewhere else. A
    viewing is filed under a link's name or under the event's own id, depending on
    what placed it. Returns ``None`` when nothing here was written for it.
    """
    key = item_key(watch)
    named = named_by_link(watch) if key else None
    for reading in (named, watch):
        if reading is None:
            continue
        prefix = f"{reading.item_id}:"
        viewing = (
            TvWatch.objects.filter(user=user, source=source, source_ref__startswith=prefix)
            .exclude(episode=None)
            .select_related("episode")
            .first()
        )
        if viewing is not None and reading.item_kind == EPISODE_ITEM:
            return viewing.episode, reading
        film = (
            Watched.objects.filter(user=user, source=source, source_ref__startswith=prefix)
            .select_related("movie")
            .first()
        )
        if film is not None:
            return film.movie, reading
    return None


# --- Saying what an episode is ------------------------------------------------


@dataclass(frozen=True)
class Landed:
    """What became of a confirmation."""

    logged: int = 0
    # Titles that were still waiting, whether or not that wrote anything new.
    linked: int = 0
    # Of those, viewings the member had taken back, and that were left that way.
    withdrawn: int = 0
    # Asked for the whole season, and what was confirmed did not line up as one.
    season_refused: bool = False


def confirm_episodes(
    *,
    connection: MediaServerConnection,
    pairs: list[tuple[int, int]],
    whole_season: bool = False,
) -> Landed:
    """Keep what a member said about these episodes and write what they watched.

    ``pairs`` are an event of each title and the episode it is. An event gone from
    the list was answered in another tab, or by a click landing twice, and is not an
    error. An episode that does not exist or has not aired is one.
    """
    with transaction.atomic():
        # Held so that a second press waits for the first and then finds nothing left.
        MediaServerConnection.objects.select_for_update().get(pk=connection.pk)
        items, _others = held_items(connection)
        by_event = {event.pk: item for item in items.values() for event in item.events}
        episodes = {
            episode.pk: episode
            for episode in TvEpisode.objects.filter(
                pk__in=[episode_pk for _event, episode_pk in pairs]
            ).select_related("season__show")
        }
        chosen = []
        for event_pk, episode_pk in pairs:
            episode = episodes.get(episode_pk)
            if episode is None or not has_aired(episode):
                raise Refused(_("That episode cannot be chosen: it has not come out."))
            item = by_event.get(event_pk)
            if item is None or not item.still_watched:
                continue
            if show_of(connection, item.watch) != episode.season.show:
                raise Refused(_("That episode is not of this series."))
            chosen.append((item, episode))
        if not _each_is_one_thing(chosen) or _taken_by_another_title(connection, chosen):
            raise Refused(_("One episode on your server is one episode here. Nothing was changed."))
        for item, episode in chosen:
            _remember_episode(connection, item, episode)
        season_refused = False
        if whole_season and chosen:
            season_refused = not _remember_season(connection, chosen)
        withdrawn = _count_withdrawn(connection.user, chosen)
        logged, runs = _log_past_episodes(connection.user, chosen, source_of(connection))
        # Before any run speaks: a graded episode leaves its run to speak for itself,
        # and a run that had already said it would then be saying it twice.
        for item, episode in chosen:
            _settle_ratings(connection.user, item, episode, source_of(connection))
        for run_pk in runs:
            _let_it_speak(run_pk)
    return Landed(
        logged=logged, linked=len(chosen), withdrawn=withdrawn, season_refused=season_refused
    )


def _each_is_one_thing(chosen) -> bool:
    keys = [item.key for item, _episode in chosen]
    episodes = [episode.pk for _item, episode in chosen]
    return len(set(keys)) == len(keys) and len(set(episodes)) == len(episodes)


def _taken_by_another_title(connection, chosen) -> bool:
    for item, episode in chosen:
        others = TitleLink.objects.filter(connection=connection, episode=episode)
        if others.exclude(key=item.key).exists():
            return True
    return False


def _count_withdrawn(user, chosen) -> int:
    return sum(
        1
        for item, episode in chosen
        if item.viewings
        and why_held(user, episode, moment_of(item.viewings[0][1], item.viewings[0][0].created_at))
        == Held.TAKEN_BACK
    )


def _remember_episode(connection, item, episode) -> None:
    watch = item.watch
    TitleLink.objects.update_or_create(
        connection=connection,
        key=item.key,
        defaults={
            "series_key": series_key(watch),
            "season_number": watch.season_number,
            "episode_number": watch.episode_number,
            "episode": episode,
        },
    )


def _remember_season(connection, chosen) -> bool:
    """Keep the distance for the whole season, if what was confirmed has just one."""
    answers = {
        (
            series_key(item.watch),
            item.watch.season_number,
            episode.season_id,
            episode.episode_number - item.watch.episode_number,
        )
        for item, episode in chosen
    }
    if len(answers) != 1:
        return False
    series, season_number, season_id, offset = answers.pop()
    TitleLink.objects.update_or_create(
        connection=connection,
        key=season_key(series, season_number),
        defaults={
            "series_key": series,
            "season_number": season_number,
            "season_id": season_id,
            "offset": offset,
        },
    )
    return True


def _log_past_episodes(user, chosen, source) -> tuple[int, list]:
    """Write the viewings, in one closed run per TMDB season, and return the runs."""
    seasons: dict = {}
    for item, episode in chosen:
        first_event, first_watch = item.viewings[0]
        moment = moment_of(first_watch, first_event.created_at)
        why = why_held(user, episode, moment)
        if why:
            _hold_item(item, why)
            continue
        live = TvWatch.objects.filter(user=user, episode=episode)
        if same_day_as(live, moment, Precision.DAY) is not None:
            _settle_item(item, InboxEvent.IGNORED, _("This was already logged on your account."))
        elif live.exclude(watched_date=None).exists():
            _hold_item(item, Held.REWATCH)
        elif live.exists():
            done = log_play(
                user, episode, named_by_link(first_watch), first_event.created_at, source=source
            )
            _settle_item(item, done.status, done.outcome)
        else:
            seasons.setdefault(episode.season_id, []).append(
                (item, episode, first_event, first_watch)
            )
    logged = 0
    runs = []
    for ticks in seasons.values():
        run, written = _log_one_run(user, ticks, source)
        logged += written
        if run is not None:
            runs.append(run.pk)
    return logged, runs


def _let_it_speak(run_pk) -> None:
    """Raise a run's one note, unless a grade leaving it already did, or took all of it."""
    run = TvWatchSession.objects.filter(pk=run_pk).first()
    if run is not None and run.activity is None and run.ticks.exists():
        settle_watch_session(run, run.last_tick_at)


def _log_one_run(user, ticks, source) -> tuple[TvWatchSession | None, int]:
    latest = max(moment_of(watch, event.created_at) for _item, _episode, event, watch in ticks)
    visibility = default_for(user)
    run = TvWatchSession.objects.create(
        user=user,
        series=ticks[0][1].season.show,
        episode=ticks[0][1],
        last_tick_at=latest,
        closed_at=latest,
        visibility=visibility,
    )
    logged = 0
    for item, episode, event, watch in ticks:
        if _tick(user, run, episode, event, watch, visibility, source):
            recompute_progress(user, episode)
            _settle_item(item, InboxEvent.PROCESSED, _("Logged as watched."))
            logged += 1
        else:
            _settle_item(item, InboxEvent.IGNORED, _("This was already logged on your account."))
    if logged:
        watches_rewritten(
            [
                rewritten
                for _i, episode, _e, _w in ticks
                for rewritten in carry_completion_up(user, episode)
            ]
        )
        return run, logged
    run.delete()
    return None, 0


def _tick(user, run, episode, event, watch, visibility, source) -> bool:
    """Write one viewing under the name a live event would give it.

    The same name, so that the same event replayed later lands on this row. Only if
    that name is taken does the episode go into it: the answer was corrected the same
    day, and the wrong viewing is still on record, taken back.
    """
    named = reference(named_by_link(watch), event.created_at)
    for name in (named, f"{named}:{episode.pk}"[:255]):
        try:
            with transaction.atomic():
                TvWatch.objects.create(
                    user=user,
                    episode=episode,
                    watched_date=moment_of(watch, event.created_at),
                    session=run,
                    source=source,
                    source_ref=name,
                    visibility=visibility,
                )
        except IntegrityError:
            continue
        take_back_giving_up(user, episode, dated=moment_of(watch, event.created_at))
        return True
    return False


def _hold_item(item: Item, why) -> None:
    """Leave a title's viewings waiting on the member again, for another reason."""
    pks = [event.pk for event in item.events if read(event.body).event != RATE]
    InboxEvent.objects.filter(pk__in=pks, status=InboxEvent.UNRESOLVED).update(
        held=why, outcome=str(Held(why).label)[:255], updated_at=timezone.now()
    )


def _settle_item(item: Item, status, outcome, spare=()) -> None:
    """Take a title off the list, sparing any rating still to be read for it.

    Through the queryset: a live event arriving meanwhile can have pushed a row out
    of the history, and saving a row that has gone raises.
    """
    pks = [
        event.pk
        for event in item.events
        if read(event.body).event != RATE and event.pk not in spare
    ]
    InboxEvent.objects.filter(pk__in=pks, status=InboxEvent.UNRESOLVED).update(
        status=status, outcome=str(outcome)[:255], updated_at=timezone.now()
    )


def _settle_ratings(user, item, subject, source) -> None:
    """Fill in a rating that was waiting on this title, the way a live event does."""
    for event in item.events:
        watch = read(event.body)
        if watch.event != RATE:
            continue
        if watch.rating is None:
            done = Done(InboxEvent.IGNORED, str(_("No rating came with that.")))
        else:
            done = act(user, GRADE, subject, watch, event.created_at, source=source)
        record(event, done)


# --- Saying what a film or a series is ----------------------------------------


def record(event, done) -> None:
    """Leave an event saying what it came to, through the queryset (it may have gone)."""
    InboxEvent.objects.filter(pk=event.pk).update(
        status=done.status,
        outcome=str(done.outcome)[:255],
        held=done.held,
        updated_at=timezone.now(),
    )


def link_film(*, connection: MediaServerConnection, event_pk: int, tmdb_id: int) -> None:
    """Keep the film a member named and write their viewings of it. Runs on a worker."""
    movie = resolve_movie(FILM_TMDB, tmdb_id) or catalogue_movie(tmdb_id)
    if not isinstance(movie, Movie):
        raise TmdbUnreachable
    with transaction.atomic():
        MediaServerConnection.objects.select_for_update().get(pk=connection.pk)
        item = item_holding(connection, event_pk)
        if item is None or not item.watch.is_movie or not item.still_watched:
            return
        TitleLink.objects.update_or_create(
            connection=connection, key=item.key, defaults={"movie": movie}
        )
        for event, watch in item.viewings:
            record(
                event,
                log_play(
                    connection.user,
                    movie,
                    named_by_link(watch),
                    event.created_at,
                    source=source_of(connection),
                ),
            )
        _settle_item(
            item,
            InboxEvent.IGNORED,
            _("Nothing more to do for that movie."),
            spare={event.pk for event, _watch in item.viewings},
        )
        _settle_ratings(connection.user, item, movie, source_of(connection))


def link_series(*, connection: MediaServerConnection, event_pk: int, tmdb_id: int) -> None:
    """Keep the series a member named, and bring in what they will choose from. On a worker."""
    show = ensure_show(tmdb_id)
    if not isinstance(show, TvShow):
        raise TmdbUnreachable
    item = item_holding(connection, event_pk)
    if item is None or item.watch.item_kind != EPISODE_ITEM or not item.still_watched:
        return
    series = series_key(item.watch)
    TitleLink.objects.update_or_create(
        connection=connection,
        key=series_link_key(series),
        defaults={"series_key": series, "show": show},
    )
    open_what_a_suggestion_reads(connection, show, item.watch)


def item_holding(connection: MediaServerConnection, event_pk: int) -> Item | None:
    """Return the title one of a connection's unresolved events is about."""
    items, _others = held_items(connection)
    return next(
        (i for i in items.values() if any(event.pk == event_pk for event in i.events)), None
    )


# --- Changing one's mind ------------------------------------------------------


def set_aside(*, connection: MediaServerConnection, event_pk: int) -> int:
    """Take a title off the list without writing anything, and say how many events went."""
    _items, others = held_items(connection)
    item = item_holding(connection, event_pk)
    pks = [event.pk for event in item.events] if item else []
    pks += [event.pk for event in others if event.pk == event_pk]
    return InboxEvent.objects.filter(pk__in=pks).update(
        status=InboxEvent.IGNORED,
        outcome=str(_("You set this aside."))[:255],
        updated_at=timezone.now(),
    )


def unlink(*, connection: MediaServerConnection, link_pk: int) -> bool:
    """Forget a link. What it already wrote stays: a viewing is taken back on its own page."""
    deleted, _kinds = TitleLink.objects.filter(connection=connection, pk=link_pk).delete()
    return bool(deleted)


# --- Answering what the entry rules held back -----------------------------------------

# What a member can say yes to; a title not out yet is corrected by picking another one.
ANSWERABLE = (Held.TAKEN_BACK, Held.REWATCH, Held.GRADE_ONLY)


def keep_held(*, connection: MediaServerConnection, event_pk: int) -> None:
    """Write what the member said yes to, by the rules it was held back under. On a worker."""
    waiting = connection.events.filter(
        pk=event_pk, status=InboxEvent.UNRESOLVED, held__in=ANSWERABLE
    )
    event = waiting.first()
    if event is None:
        return
    # Placed before the hold: it may reach TMDB.
    watch, subject = _placed(connection, read(event.body))
    if subject is None:
        return
    marked = _marked_with(connection, watch) if event.held == Held.REWATCH else {}
    with transaction.atomic():
        MediaServerConnection.objects.select_for_update().get(pk=connection.pk)
        event = waiting.first()
        if event is None:
            return
        try:
            _keep(connection, event, watch, subject, marked)
        except NotOutYet:
            record(event, held_back(Held.NOT_OUT))
        except BeforeTheFirst as refused:
            record(event, Done(InboxEvent.IGNORED, before_the_first(refused)))


def _keep(connection, event, watch, subject, marked) -> None:
    user, source = connection.user, source_of(connection)
    with transaction.atomic():
        if event.held == Held.GRADE_ONLY:
            record(event, grade(user, subject, watch, source=source, kept=ANSWERABLE))
        elif event.held == Held.REWATCH and isinstance(subject, TvEpisode):
            _rewatched(connection, event, watch, subject, marked)
        elif event.held == Held.REWATCH and isinstance(subject, TvShow | TvSeason):
            record(
                event,
                rewatch_whole(user, subject, moment_of(watch, event.created_at), source=source),
            )
        elif isinstance(subject, TvShow | TvSeason):
            record(
                event,
                act(user, WATCH, subject, watch, event.created_at, source=source, kept=ANSWERABLE),
            )
        else:
            record(
                event,
                log_play(user, subject, watch, event.created_at, source=source, kept=ANSWERABLE),
            )


def _placed(connection, watch):
    """The event as a link reads it, and the title here it is about."""
    said = what_was_said(connection, watch)
    if said.answers:
        return named_by_link(watch), said.subject
    return watch, subject_of(watch)[0]


def _marked_with(connection, watch) -> dict:
    """The rewatches one mark left waiting, placed: event, reading and title, by event."""
    marked = {}
    for other in connection.events.filter(status=InboxEvent.UNRESOLVED, held=Held.REWATCH):
        said = read(other.body)
        if together(said.played_at, watch.played_at) and series_key(said) == series_key(watch):
            marked[other.pk] = (other, *_placed(connection, said))
    return marked


def _rewatched(connection, event, watch, episode, marked) -> None:
    """A rewatch of what one mark covered: the whole season or series as one, else the episode."""
    still = set(
        InboxEvent.objects.filter(pk__in=marked, status=InboxEvent.UNRESOLVED).values_list(
            "pk", flat=True
        )
    )
    marked = {pk: one for pk, one in marked.items() if pk in still}
    whole = whole_of(episode.season.show, [subject for _o, _w, subject in marked.values()])
    user = connection.user
    if whole is None:
        record(
            event,
            log_play(
                user,
                episode,
                watch,
                event.created_at,
                source=source_of(connection),
                kept=ANSWERABLE,
            ),
        )
        return
    done = rewatch_whole(
        user, whole, moment_of(watch, event.created_at), source=source_of(connection)
    )
    for other, _watch, _subject in marked.values():
        record(other, done)
