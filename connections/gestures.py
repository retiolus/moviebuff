"""What a media server's play, mark, unmark or grade writes, through the site's own doors."""

from __future__ import annotations

from dataclasses import dataclass

from django.db import IntegrityError, transaction
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from connectors.plugin_payload import EPISODE_ITEM
from moviebuff.viewing_dates import Precision, is_news, start_of
from moviebuff.viewings import (
    BeforeTheFirst,
    Held,
    before_the_first,
    given_grade,
    graded_at,
    is_to_come,
    same_day_as,
    taken_back_that_day,
)
from moviebuff.visibility import default_for
from movies.entries import log_viewing as log_film_viewing
from movies.entries import remove_viewing as remove_film_viewing
from movies.models import Movie, Watched, WatchedRemoval
from movies.publishing import publish_viewing, said
from movies.selectors import logged_entry
from movies.selectors import may_be_logged as film_may_be_logged
from tv.models import TvEpisode, TvSeason, TvShow, TvWatch, TvWatchRemoval, subject_field
from tv.selectors import logged_watch, released_episodes_under
from tv.services.entries import catch_up
from tv.services.entries import log_viewing as log_tv_viewing
from tv.services.progress import clear_progress, recompute_progress
from tv.services.removals import clear_ticks_from, take_back
from tv.services.runs import settle_watch_session
from tv.services.viewings import may_be_logged, set_watched, tick_in_a_run
from tv.services.watchlist import clear_watchlist_after

from .entries import GRADE, TAKE_BACK
from .models import InboxEvent


@dataclass(frozen=True)
class Done:
    """What an event came to: its row's status and sentence, and why it waits, if it does."""

    status: str
    outcome: str
    held: str = ""


def held(why: str) -> Done:
    return Done(InboxEvent.UNRESOLVED, str(Held(why).label), why)


ALREADY = _("This viewing was already recorded from your media server.")


LOGGED = _("Logged as watched.")


def reference(watch, stamped) -> str:
    """Name a viewing as the far side does: one item, on one day.

    The day is the play's, else the day the event arrived: a replay lands on the row it wrote.
    """
    # The member's day, as the rewatch check reads it: two days there are never one name.
    day = timezone.localdate(watch.played_at or stamped)
    return f"{watch.item_id}:{day.isoformat()}"[:255]


def moment_of(watch, stamped):
    """When a play is logged: its real time today, its day alone on any other."""
    played = watch.played_at or stamped
    if timezone.localdate(played) == timezone.localdate():
        return played
    return start_of(timezone.localdate(played), Precision.DAY)


def act(user, action, subject, watch, stamped, *, source, kept=()) -> Done:
    if action == TAKE_BACK:
        return take_back_plays(user, [(watch, subject)], source=source)
    if action == GRADE:
        return grade(user, subject, watch, source=source)
    if isinstance(subject, TvShow | TvSeason):
        plays = [(watch, stamped, episode) for episode in released_episodes_under(subject)]
        return _one_answer(log_burst(user, plays, source=source, kept=kept))
    return log_play(user, subject, watch, stamped, source=source)


def _one_answer(done: dict) -> Done:
    """What a mark on a whole season or series came to, from what each episode did."""
    answers = list(done.values())
    for status in (InboxEvent.PROCESSED, InboxEvent.UNRESOLVED):
        if any(answer.status == status for answer in answers):
            return next(answer for answer in answers if answer.status == status)
    return Done(InboxEvent.IGNORED, str(ALREADY))


def _viewings(user, subject):
    if isinstance(subject, Movie):
        return Watched.objects.filter(user=user, movie=subject)
    return TvWatch.objects.filter(user=user, **{subject_field(subject): subject})


def _removals(user, subject):
    if isinstance(subject, Movie):
        return WatchedRemoval.objects.filter(user=user, movie=subject)
    return TvWatchRemoval.objects.filter(user=user, **{subject_field(subject): subject})


def why_held(user, subject, moment) -> str:
    out = film_may_be_logged(subject) if isinstance(subject, Movie) else may_be_logged(subject)
    if not out:
        return Held.NOT_OUT
    if is_to_come(moment, Precision.DAY):
        return Held.TO_COME
    if taken_back_that_day(
        _removals(user, subject), _viewings(user, subject), moment, Precision.DAY
    ):
        return Held.TAKEN_BACK
    return ""


def log_play(user, subject, watch, stamped, *, source, kept=()) -> Done:
    """Log one play of a film or an episode; ``kept`` are the reasons the member answered."""
    moment = moment_of(watch, stamped)
    why = why_held(user, subject, moment)
    if why and why not in kept:
        return held(why)
    viewings = _viewings(user, subject)
    if same_day_as(viewings, moment, Precision.DAY) is not None:
        return Done(InboxEvent.IGNORED, str(ALREADY))
    rewatch = viewings.exclude(watched_date=None).exists()
    if rewatch and Held.REWATCH not in kept:
        return held(Held.REWATCH)
    name = reference(watch, stamped)
    first = not viewings.exists()
    try:
        with transaction.atomic():
            _free(user, subject, source, name)
            if isinstance(subject, Movie):
                _film(user, subject, watch, moment, source, name, graded=first, rewatch=rewatch)
            elif first and timezone.localdate(moment) == timezone.localdate():
                _into_the_evening(user, subject, moment, source, name)
            else:
                _episode(user, subject, watch, moment, source, name, graded=first, rewatch=rewatch)
    except IntegrityError:
        return Done(InboxEvent.IGNORED, str(ALREADY))
    except BeforeTheFirst as refused:
        return Done(InboxEvent.IGNORED, before_the_first(refused))
    return Done(InboxEvent.PROCESSED, str(LOGGED))


def _free(user, subject, source, name) -> None:
    """Take a name off the taken-back viewing that bore it, for the one put back."""
    model = Watched if isinstance(subject, Movie) else TvWatch
    model.all_viewings.filter(
        user=user, source=source, source_ref=name, removed_at__isnull=False
    ).update(source_ref="")


def _film(user, movie, watch, moment, source, name, *, graded, rewatch) -> None:
    log_film_viewing(
        user,
        Watched(user=user, movie=movie, source=source, source_ref=name),
        watched_date=moment,
        watched_precision=Precision.DAY,
        rating=watch.rating if graded else None,
        review="",
        spoiler=False,
        visibility=default_for(user),
        rewatch=rewatch,
    )


def _episode(user, episode, watch, moment, source, name, *, graded, rewatch) -> None:
    log_tv_viewing(
        user,
        TvWatch(
            user=user,
            episode=episode,
            watched_date=moment,
            watched_precision=Precision.DAY,
            rating=watch.rating if graded else None,
            visibility=default_for(user),
            source=source,
            source_ref=name,
        ),
        was=None,
        rewatch=rewatch,
    )


def _into_the_evening(user, episode, moment, source, name) -> None:
    sent = is_news(moment, Precision.DAY)
    entry = tick_in_a_run(user, episode, moment, source=source, source_ref=name, sent=sent)
    settle_watch_session(entry.session, moment, sent=sent)
    clear_watchlist_after(entry)


def log_burst(user, plays, *, source, kept=()) -> dict:
    """Log ``(watch, stamped, episode)`` marked together as one post; answers keyed by place.

    A whole season or series becomes its viewing; all seen already waits as a rewatch.
    """
    done = {}
    if not plays:
        return done
    watch, stamped, _episode = plays[0]
    moment = moment_of(watch, stamped)
    writable, named = [], set()
    for index, (play, arrived, episode) in enumerate(plays):
        why = why_held(user, episode, moment)
        if episode.pk in named:
            done[index] = Done(InboxEvent.IGNORED, str(ALREADY))
        elif why and why not in kept:
            done[index] = held(why)
        else:
            named.add(episode.pk)
            writable.append((index, play, arrived, episode))
    episodes = [episode for _i, _p, _a, episode in writable]
    viewings = TvWatch.objects.filter(user=user, episode__in=episodes)
    seen = set(viewings.values_list("episode_id", flat=True))
    today = {
        pk
        for pk in seen
        if same_day_as(viewings.filter(episode_id=pk), moment, Precision.DAY) is not None
    }
    missing = [play for play in writable if play[3].pk not in seen]
    for index, _play, _arrived, episode in writable:
        if episode.pk in today:
            done[index] = Done(InboxEvent.IGNORED, str(ALREADY))
        elif episode.pk in seen:
            done[index] = (
                held(Held.REWATCH)
                if not missing and Held.REWATCH not in kept
                else Done(InboxEvent.IGNORED, str(_("This was already logged on your account.")))
            )
    if missing:
        with transaction.atomic():
            _write_burst(user, missing, [play[3] for play in writable], moment, source)
        for index, *_rest in missing:
            done[index] = Done(InboxEvent.PROCESSED, str(LOGGED))
    return done


def _write_burst(user, missing, marked, moment, source) -> None:
    episodes = [episode for _i, _p, _a, episode in missing]
    names = {episode.pk: _name(play, arrived, episode) for _i, play, arrived, episode in missing}
    sent = is_news(moment, Precision.DAY)
    show = episodes[0].season.show
    whole = whole_of(show, marked)
    if whole is not None and logged_watch(whole, user) is None:
        viewing = set_watched(
            user,
            whole,
            episodes_watched=episodes,
            watched_date=moment,
            watched_precision=Precision.DAY,
            visibility=default_for(user),
            source=source,
            sent=sent,
        )
        play, arrived = missing[0][1], missing[0][2]
        if play.item_kind != EPISODE_ITEM:
            TvWatch.objects.filter(pk=viewing.pk).update(source_ref=reference(play, arrived))
    else:
        catch_up(user, episodes, watched_date=moment, visibility=default_for(user))
    for pk, name in names.items():
        TvWatch.all_viewings.filter(
            user=user, source=source, source_ref=name, removed_at__isnull=False
        ).update(source_ref="")
        TvWatch.objects.filter(user=user, episode_id=pk, source_ref="").update(
            source=source, source_ref=name
        )


def _name(watch, stamped, episode) -> str:
    """An episode's own name, or its series' with the episode added when the mark was on it."""
    name = reference(watch, stamped)
    return name if watch.item_kind == EPISODE_ITEM else f"{name}:{episode.pk}"[:255]


def whole_of(show, marked):
    """The series or the one season every episode of which was marked, if any."""
    marked = {episode.pk for episode in marked}
    numbered = [e for e in released_episodes_under(show) if e.season.season_number > 0]
    if numbered and {episode.pk for episode in numbered} <= marked:
        return show
    seasons = {episode.season for episode in numbered if episode.pk in marked}
    if len(seasons) != 1:
        return None
    season = seasons.pop()
    out = {episode.pk for episode in released_episodes_under(season)}
    return season if out and out <= marked else None


def take_back_plays(user, plays, *, source) -> Done:
    """Take back what this source wrote for these titles, by the hour rule, and nothing else.

    A season or a series viewing it wrote above an episode taken back goes with it.
    """
    films, watches, containers = [], [], []
    for watch, subject in plays:
        prefix = f"{watch.item_id}:"
        if isinstance(subject, Movie):
            films += list(
                _viewings(user, subject).filter(source=source, source_ref__startswith=prefix)
            )
            continue
        watches += list(
            TvWatch.objects.filter(user=user, source=source, source_ref__startswith=prefix)
        )
        if not isinstance(subject, TvEpisode):
            containers.append(subject)
    if not (films or watches or containers):
        return Done(
            InboxEvent.IGNORED, str(_("Nothing this connection logged for that is on record."))
        )
    with transaction.atomic():
        for entry in films:
            remove_film_viewing(entry)
        above = [watch for watch in _written_above(user, watches, source) if watch not in watches]
        take_back([*watches, *above])
        for subject in containers:
            clear_ticks_from(user, subject, source)
            if not _viewings(user, subject).exists():
                clear_progress(user, subject)
        for watch in watches:
            recompute_progress(user, watch.subject)
    return Done(InboxEvent.PROCESSED, str(_("Taken back off your watched list.")))


def _written_above(user, watches, source) -> list:
    episodes = [watch.episode for watch in watches if watch.episode_id]
    seasons = {episode.season_id for episode in episodes}
    shows = {episode.season.show_id for episode in episodes}
    return list(
        TvWatch.objects.filter(user=user, source=source, season_id__in=seasons)
        | TvWatch.objects.filter(user=user, source=source, show_id__in=shows)
    )


def grade(user, subject, watch, *, source, kept=()) -> Done:
    """Fill a grade in where none was given; with no viewing to hold it, it waits."""
    if not (film_may_be_logged(subject) if isinstance(subject, Movie) else may_be_logged(subject)):
        return held(Held.NOT_OUT)
    if isinstance(subject, Movie):
        entry = logged_entry(subject, user)
    else:
        entry = logged_watch(subject, user)
    if entry is None:
        if Held.GRADE_ONLY not in kept:
            return held(Held.GRADE_ONLY)
        return _graded_viewing(user, subject, watch, source)
    if entry.rating is not None:
        return Done(
            InboxEvent.IGNORED, str(_("You had already graded that here, so your grade stands."))
        )
    if isinstance(subject, Movie):
        before = said(entry)
        given = given_grade(entry)
        entry.rating = watch.rating
        entry.graded_at = graded_at((entry.rating, entry.review, entry.spoiler), given)
        with transaction.atomic():
            entry.save(update_fields=["rating", "graded_at"])
            if said(entry) != before:
                publish_viewing(entry, sent=is_news(entry.watched_date, entry.watched_precision))
    else:
        set_watched(user, subject, rating=watch.rating, fill_only=True)
    return Done(InboxEvent.PROCESSED, str(_("Added the rating you had not recorded.")))


def _graded_viewing(user, subject, watch, source) -> Done:
    """Log a title graded on the server as seen on an unknown day, with its grade."""
    undated = {"watched_date": None, "watched_precision": Precision.UNKNOWN}
    visibility = default_for(user)
    if isinstance(subject, Movie):
        log_film_viewing(
            user,
            Watched(user=user, movie=subject, source=source),
            **undated,
            rating=watch.rating,
            review="",
            spoiler=False,
            visibility=visibility,
        )
    else:
        log_tv_viewing(
            user,
            TvWatch(
                user=user,
                rating=watch.rating,
                visibility=visibility,
                source=source,
                **undated,
                **{subject_field(subject): subject},
            ),
            was=None,
        )
    return Done(InboxEvent.PROCESSED, str(_("Logged with its rating.")))


def rewatch_whole(user, subject, moment, *, source) -> Done:
    """Log a season or a series seen again at ``moment``: one "Rewatched" post."""
    written = log_tv_viewing(
        user,
        TvWatch(
            user=user,
            watched_date=moment,
            watched_precision=Precision.DAY,
            visibility=default_for(user),
            source=source,
            **{subject_field(subject): subject},
        ),
        was=None,
        rewatch=True,
    )
    if written is None:
        return Done(InboxEvent.IGNORED, str(ALREADY))
    return Done(InboxEvent.PROCESSED, str(LOGGED))
