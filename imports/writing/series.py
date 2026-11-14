"""Writing a series, a season or an episode an import names onto the member's account.

Under the rule :mod:`imports.services` states: complete, never replace.
"""

from __future__ import annotations

from django.utils.translation import gettext_lazy as _
from django.utils.translation import ngettext

from imports.sources import DROPPED, WATCHED, WATCHING, WATCHLIST
from imports.writing.shared import viewing_date
from moviebuff.viewing_dates import Precision
from tv.models import TvEpisode, TvProgress, TvSeason, TvShow, TvWatch, TvWatchlist
from tv.services import (
    ensure_season,
    last_episode_seen,
    released_episodes_under,
    set_progress,
    set_watched,
    set_watchlist,
    tick_episodes,
)

# How long a review may be. A source is free to hand over more than the column holds.
TV_REVIEW_LIMIT = 2000


def write_series(user, item, subject):
    """Write one series, season or episode row, returning what it did or ``""``."""
    if item.shelf == WATCHED:
        return _write_watched(user, item, subject)
    # A media server's season short of played through claims no shelf, and says how
    # far it got. Same writing: what counts is what ends up seen of TMDB's season.
    if not item.shelf and item.episodes_watched and isinstance(subject, TvSeason):
        return _write_watched(user, item, subject)
    if item.shelf not in (WATCHLIST, WATCHING, DROPPED):
        return ""

    done = []
    if item.shelf in (WATCHING, DROPPED):
        # How far they got is real, and the list is the only place it is written
        # down. A series dropped at nineteen of twenty-six keeps those nineteen,
        # so the progress reads what happened rather than nothing at all.
        seen = _watched_under(subject, item)
        if seen:
            ticked = tick_episodes(user, seen, **viewing_date(item.watched_date))
            if ticked:
                done.append(_ticked_off(len(ticked)))
    # A standing the member set by hand is theirs. A list saying "dropped" about
    # a series they have since marked watched does not get to move it. An episode
    # holds neither standing, so a row naming one leaves only its tick behind.
    if not isinstance(subject, TvEpisode) and _put_on_shelf(user, subject, item.shelf):
        done.insert(0, _("Put on your shelf."))
    return " ".join(str(line) for line in done)


def _write_watched(user, item, subject):
    """Write a row saying these were watched: a viewing, if it is about all of it."""
    seen = _watched_under(subject, item)
    dated = viewing_date(item.watched_date)
    if isinstance(subject, TvSeason):
        if not seen and (item.episode_numbers or item.episode_offset or not item.shelf):
            # It named episodes this season does not hold, or only said how far it got,
            # which is not the same as saying it was watched: set_watched would read
            # nothing to tick as taking their word for the whole season.
            return ""
        if seen:
            ticked = tick_episodes(user, seen, **dated)
            if _finished(user, subject):
                # The viewing speaks for all of it, whichever row got here last.
                seen = list(subject.episodes.filter(pk__in=_ticks_in(user, subject)))
                last = last_episode_seen(user, subject)
                dated = {
                    "watched_date": last,
                    "watched_precision": Precision.DAY if last else Precision.UNKNOWN,
                }
            elif item.rating is None and not item.review:
                # Watched all of itself is not all of a season TMDB files several of a
                # source's under, and the note a viewing raises would say "Season 1" to
                # everybody. So it stays ticks, unless it has a grade or a review to
                # put somewhere, until the row that leaves nothing unseen.
                return _ticked_off(len(ticked)) if ticked else ""
    set_watched(
        user,
        subject,
        episodes_watched=seen,
        **dated,
        rating=item.rating,
        review=(item.review or "")[:TV_REVIEW_LIMIT],
        fill_only=True,
    )
    return _("Logged as watched.")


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


def _put_on_shelf(user, subject, shelf) -> bool:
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
        set_watchlist(user, subject)
        return True
    if TvProgress.objects.live().filter(user=user, derived=False, **{field: subject}).exists():
        return False
    set_progress(user, subject, shelf)
    return True


def _watched_under(subject, item):
    """Return the episodes of ``subject`` this row says were seen.

    Named ones where the source named them, and the first so many otherwise. Only
    a season can be answered by name — the numbers a source hands over are the
    season's own, and the same figures under a series would name one episode in
    every season of it. They count from where the row starts inside the season.
    """
    if item.episode_numbers and isinstance(subject, TvSeason):
        numbers = [number + item.episode_offset for number in item.episode_numbers]
        window = subject.episodes.filter(episode_number__in=numbers)
        return list(window.order_by("episode_number"))
    return _episodes_under(subject, item.episodes_watched, item.episode_offset)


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
