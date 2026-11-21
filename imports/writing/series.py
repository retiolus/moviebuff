"""Writing a series, a season or an episode an import names onto the member's account.

Under the rule :mod:`imports.services` states: complete, never replace.
"""

from __future__ import annotations

from collections import defaultdict

from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from django.utils.translation import ngettext

from imports.sources import DROPPED, WATCHED, WATCHING, WATCHLIST
from imports.writing.shared import Unwritten, day_of, joined, viewing_date
from moviebuff.viewing_dates import Precision
from moviebuff.viewings import Held, taken_back_that_day
from moviebuff.visibility import default_for
from tv.models import (
    TvEpisode,
    TvProgress,
    TvSeason,
    TvShow,
    TvWatch,
    TvWatchlist,
    TvWatchRemoval,
    subject_field,
)
from tv.selectors import released_episodes_under
from tv.services.catalogue import ensure_season
from tv.services.completion import last_episode_seen
from tv.services.entries import log_viewing
from tv.services.progress import set_progress
from tv.services.removals import viewings_under
from tv.services.viewings import has_aired, set_watched, tick_episodes
from tv.services.watchlist import set_watchlist

# How long a review may be. A source is free to hand over more than the column holds.
TV_REVIEW_LIMIT = 2000


def held_series(user, item, subject) -> str:
    """Why the entry rules hold this row back until the member ticks it, or ``""``."""
    graded = item.rating is not None or bool(item.review)
    if item.shelf == WATCHLIST or not (item.shelf or item.episodes_watched or graded):
        return ""
    if not has_aired(subject):
        return Held.NOT_OUT
    if not (item.shelf or item.episodes_watched):
        return "" if viewings_under(user, subject).exists() else Held.GRADE_ONLY
    today = timezone.localdate()
    days = [item.watched_date, *(day_of(on) for on in (item.episode_days or {}).values())]
    if any(day is not None and day > today for day in days):
        return Held.TO_COME
    if _taken_back(user, item, _named_here(subject, item), subject):
        return Held.TAKEN_BACK
    return ""


def write_series(user, item, subject, source):
    """Write one series, season or episode row, returning what it did or ``""``."""
    if isinstance(subject, TvShow) and item.lone_episode:
        # Put right by hand onto a whole series: which of its episodes this is was
        # the one thing the row needed, and choosing the series cannot say.
        return Unwritten(
            _("A single episode cannot be put on a whole series: nothing was written.")
        )
    held = held_series(user, item, subject)
    if held in (Held.NOT_OUT, Held.TO_COME) or (held and held != item.held):
        return Unwritten(Held(held).label)
    if held == Held.GRADE_ONLY:
        return _graded(user, item, subject, source)
    if item.shelf == WATCHED:
        return _write_watched(user, item, subject, source)
    # A media server's season short of played through claims no shelf, and says how
    # far it got. Same writing: what counts is what ends up seen of TMDB's season.
    if not item.shelf and item.episodes_watched and isinstance(subject, TvSeason):
        return _write_watched(user, item, subject, source)
    if isinstance(subject, TvShow) and not item.episodes_watched and item.shelf in ("", DROPPED):
        return _write_series_said(user, item, subject, source)
    if item.shelf not in (WATCHLIST, WATCHING, DROPPED):
        return ""

    done = []
    if item.shelf in (WATCHING, DROPPED):
        # How far they got is real, and the list is the only place it is written
        # down. A series dropped at nineteen of twenty-six keeps those nineteen,
        # so the progress reads what happened rather than nothing at all.
        seen = _watched_under(subject, item)
        if seen:
            ticked = _tick(user, item, seen, source)
            if ticked:
                done.append(_ticked_off(len(ticked)))
    # A standing the member set by hand is theirs. A list saying "dropped" about
    # a series they have since marked watched does not get to move it. An episode
    # holds neither standing, so a row naming one leaves only its tick behind.
    if not isinstance(subject, TvEpisode) and _put_on_shelf(user, subject, item.shelf, source):
        done.insert(0, _("Put on your shelf."))
    return " ".join(str(line) for line in done)


def _graded(user, item, subject, source) -> str:
    """Log a title graded and never logged as seen on an unknown day; no episode is ticked."""
    review = (item.review or "")[:TV_REVIEW_LIMIT]
    log_viewing(
        user,
        TvWatch(
            user=user,
            watched_date=None,
            watched_precision=Precision.UNKNOWN,
            rating=item.rating,
            review=review,
            spoiler=bool(item.spoiler and review),
            visibility=default_for(user),
            source=source,
            **{subject_field(subject): subject},
        ),
        was=None,
        imported=True,
    )
    return _("Logged as watched.")


def _write_watched(user, item, subject, source):
    """Write a row saying these were watched: a viewing, if it is about all of it."""
    named = _watched_under(subject, item, aired_only=False)
    seen = [episode for episode in named if has_aired(episode)]
    if named and not seen:
        return ""
    dated = viewing_date(item.watched_date)
    done = []
    if isinstance(subject, TvSeason):
        if not seen and (item.episode_numbers or item.episode_offset or not item.shelf):
            # It named episodes this season does not hold, or only said how far it got,
            # which is not the same as saying it was watched: set_watched would read
            # nothing to tick as taking their word for the whole season.
            return ""
        if seen:
            ticked = _tick(user, item, seen, source)
            done = [
                _ticked_off(len(ticked)) if ticked else "",
                _grade_episodes(user, item, subject, source),
            ]
            if _finished(user, subject):
                # The viewing speaks for all of it, whichever row got here last.
                seen = list(subject.episodes.filter(pk__in=_ticks_in(user, subject)))
                dated = _last_seen(user, subject)
                done = done[1:]
            elif not item.shelf:
                # Only part of the season, so no viewing of it: one would say it was
                # watched through. Its grade and review are left out, and said to be.
                return _reported(done, _left_out(item))
            elif item.rating is None and not item.review:
                # Watched all of itself is not all of a season TMDB files several of a
                # source's under, and the note a viewing raises would say "Season 1" to
                # everybody. So it stays ticks, unless it has a grade or a review to
                # put somewhere, until the row that leaves nothing unseen.
                return joined(*done)
    logged = _watch_through(
        user,
        subject,
        source=source,
        episodes_watched=seen,
        **dated,
        rating=item.rating,
        review=(item.review or "")[:TV_REVIEW_LIMIT],
        spoiler=item.spoiler,
    )
    return joined(logged, *done)


def _write_series_said(user, item, show, source):
    """Write what a source says of a series whose episodes came on its seasons.

    Its seasons are written first (a source lists them before their series), so whether
    the series is finished is known by now. A finished series takes the grade and
    the review on its viewing and is never called dropped. One still under way may
    be dropped, but gets no viewing: that would say it was watched through, so its
    grade and its review are left out, and the result says so.
    """
    finished = (
        TvProgress.objects.live().filter(user=user, show=show, state=TvProgress.WATCHED).exists()
    )
    done = []
    if finished and (item.rating is not None or item.review):
        done.append(
            _watch_through(
                user,
                show,
                source=source,
                **_last_seen(user, show),
                rating=item.rating,
                review=(item.review or "")[:TV_REVIEW_LIMIT],
                spoiler=item.spoiler,
            )
        )
    elif not finished:
        if item.shelf == DROPPED and _put_on_shelf(user, show, DROPPED, source):
            done.append(_("Put on your shelf."))
        return _reported(done, _left_out(item))
    return joined(*done)


def _watch_through(user, subject, **viewing) -> str:
    """Log ``subject`` as watched through, filling gaps only, and say so if it changed.

    Read the same file again and nothing changes, which the result has to say
    rather than claim the series was logged a second time.
    """
    before = _viewing_of(user, subject)
    set_watched(user, subject, fill_only=True, sent=False, quiet=True, **viewing)
    return _("Logged as watched.") if _viewing_of(user, subject) != before else ""


def _viewing_of(user, subject):
    return (
        TvWatch.objects.filter(user=user, **{subject_field(subject): subject})
        .values_list("pk", "rating", "review")
        .first()
    )


def _tick(user, item, episodes, source):
    """Tick episodes off, each on the day the source says it was first seen.

    A source that dates the season as a whole has every episode take that date.
    """
    if not item.episode_days:
        return tick_episodes(user, episodes, **viewing_date(item.watched_date), source=source)
    by_day = defaultdict(list)
    for episode in episodes:
        number = str(episode.episode_number - item.episode_offset)
        by_day[day_of(item.episode_days.get(number))].append(episode)
    ticked = []
    for day, group in by_day.items():
        ticked += tick_episodes(user, group, **viewing_date(day), source=source)
    return ticked


def _grade_episodes(user, item, season, source) -> str:
    """Put the grades given to single episodes on their viewings, where they have none."""
    graded = 0
    for number, rating in (item.episode_ratings or {}).items():
        episode = season.episodes.filter(episode_number=int(number) + item.episode_offset).first()
        if episode is None or not has_aired(episode):
            continue
        if TvWatch.objects.filter(user=user, episode=episode, rating__isnull=False).exists():
            continue
        set_watched(
            user,
            episode,
            **viewing_date(day_of(item.episode_days.get(number))),
            rating=rating,
            fill_only=True,
            sent=False,
            quiet=True,
            source=source,
        )
        graded += 1
    if not graded:
        return ""
    return ngettext(
        "Added %(count)s episode rating.", "Added %(count)s episode ratings.", graded
    ) % {"count": graded}


def _taken_back(user, item, episodes, subject) -> bool:
    """Whether the member took back a viewing this row names, on the day it gives."""
    if not TvWatchRemoval.objects.filter(user=user).exists():
        return False
    rows = [(subject_field(subject), subject, item.watched_date)]
    traced = set(
        TvWatchRemoval.objects.filter(user=user, episode__in=episodes).values_list(
            "episode_id", flat=True
        )
    )
    for episode in episodes:
        if episode.pk in traced:
            number = str(episode.episode_number - item.episode_offset)
            day = day_of((item.episode_days or {}).get(number)) or item.watched_date
            rows.append(("episode", episode, day))
    for field, title, day in rows:
        dated = viewing_date(day)
        if taken_back_that_day(
            TvWatchRemoval.objects.filter(user=user, **{field: title}),
            TvWatch.objects.filter(user=user, **{field: title}),
            dated["watched_date"],
            dated["watched_precision"],
        ):
            return True
    return False


def _left_out(item) -> str:
    """Say which of a grade and a review an unfinished series or season did not take."""
    if item.rating is not None and item.review:
        return _("Not finished, so its rating and review were left out.")
    if item.rating is not None:
        return _("Not finished, so its rating was left out.")
    if item.review:
        return _("Not finished, so its review was left out.")
    return ""


def _last_seen(user, subject) -> dict:
    last = last_episode_seen(user, subject)
    return {"watched_date": last, "watched_precision": Precision.DAY if last else Precision.UNKNOWN}


def _reported(done, said) -> str:
    """Join what was written to what was not, marking a row that wrote nothing."""
    text = joined(*done, said)
    return text if any(done) else Unwritten(text)


def _finished(user, season) -> bool:
    """Whether a member has seen everything of a season that has come out.

    An episode numbered 0 is out of the run a source counts from one, as a special is.
    """
    if season.episode_count > season.episodes.count():
        return False
    aired = {
        episode.pk for episode in released_episodes_under(season) if episode.episode_number > 0
    }
    return bool(aired) and not aired - set(_ticks_in(user, season))


def _ticks_in(user, season):
    return TvWatch.objects.filter(user=user, episode__season=season).values_list(
        "episode_id", flat=True
    )


def _ticked_off(count) -> str:
    return ngettext("Ticked off %(count)s episode.", "Ticked off %(count)s episodes.", count) % {
        "count": count
    }


def _put_on_shelf(user, subject, shelf, source) -> bool:
    """File the list's standing on whichever axis it belongs to, if that axis is free.

    The two are independent — see :class:`tv.models.TvWatchlist` against
    :class:`tv.models.TvProgress` — so a list saying "I mean to watch this" and a
    standing the member already reached are not in competition, and each is left
    alone only by a row of its own kind.

    On the fact axis it is a standing the member *typed* that stops this, not a
    counted one. A list saying "dropped at nineteen of twenty-six" states both
    things at once, and ticking those nineteen leaves a counted "under way" behind
    that would otherwise refuse the very word the same row came to record.
    """
    field = "show" if isinstance(subject, TvShow) else "season"
    if shelf == WATCHLIST:
        if TvWatchlist.objects.live().filter(user=user, **{field: subject}).exists():
            return False
        set_watchlist(user, subject, source=source, sent=False)
        return True
    standing = TvProgress.objects.live().filter(user=user, **{field: subject})
    if standing.filter(derived=False).exists():
        return False
    if shelf == WATCHING and standing.filter(state=TvProgress.WATCHED).exists():
        # Every episode is already ticked: a row saying it is under way, and not
        # how far, says less than that, and must not take it back.
        return False
    set_progress(user, subject, shelf, source=source, sent=False)
    return True


def _watched_under(subject, item, *, aired_only=True):
    """Return the episodes of ``subject`` this row says were seen.

    Named ones where the source named them, and the first so many otherwise. Only
    a season can be answered by name — the numbers a source hands over are the
    season's own, and the same figures under a series would name one episode in
    every season of it. They count from where the row starts inside the season.
    """
    if item.episode_numbers and isinstance(subject, TvSeason):
        numbers = [number + item.episode_offset for number in item.episode_numbers]
        window = list(
            subject.episodes.filter(episode_number__in=numbers).order_by("episode_number")
        )
    else:
        window = _episodes_under(subject, item.episodes_watched, item.episode_offset)
    return [episode for episode in window if has_aired(episode) or not aired_only]


def _named_here(subject, item):
    """The episodes this row names among those already catalogued, opening nothing."""
    if isinstance(subject, TvEpisode):
        return [subject]
    if isinstance(subject, TvSeason):
        return _watched_under(subject, item)
    episodes = TvEpisode.objects.filter(season__show=subject, season__season_number__gt=0)
    ordered = episodes.order_by("season__season_number", "episode_number")
    return list(ordered[: item.episodes_watched])


def _episodes_under(subject, count, offset=0):
    """Return ``count`` episodes of a subject, from ``offset``, in airing order.

    What lets a series import as more than a standing: MyAnimeList says how far a
    member got, and ticking exactly that many episodes is what makes the progress
    bar read what they actually watched rather than all or nothing.

    ``offset`` is where the entry starts inside the season, and it is what tells
    two cours apart. A list numbers each cour from one; TMDB numbers the season
    straight through; so a season is often two rows here, and without the offset
    both of them would tick its first episodes and the second cour would go
    unrecorded. Only a season is offset — a row naming a whole series names all
    of it, from the beginning.

    A season's episodes are already catalogued — the matcher opened it to resolve
    the season. A show's are not, so its seasons are opened here, in order, until
    the count is used up: a member who stopped four seasons in costs four calls,
    not one per season the series ever had.
    """
    if not count:
        return []
    if isinstance(subject, TvSeason):
        window = subject.episodes.order_by("episode_number")[offset : offset + count]
        return list(window)
    if not isinstance(subject, TvShow):
        return []
    found = []
    # Specials are numbered outside the run a list counts, so season 0 is skipped.
    for season in subject.seasons.filter(season_number__gt=0).order_by("season_number"):
        if len(found) >= count:
            break
        opened = ensure_season(subject, season.season_number) or season
        found.extend(opened.episodes.order_by("episode_number")[: count - len(found)])
    return found
