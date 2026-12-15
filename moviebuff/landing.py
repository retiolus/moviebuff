"""The page a guest lands on: the best rated titles, the services, and members' latest grades.

Nothing is dated and a thin section is not drawn: a quiet server must not look abandoned.
"""

from __future__ import annotations

import random
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta

from django.conf import settings
from django.core.cache import cache
from django.db.models import Avg, Count, Exists, OuterRef, Q, QuerySet
from django.shortcuts import redirect, render
from django.utils import timezone
from django.utils.translation import get_language, pgettext_lazy

from connections.known_services import KNOWN
from fedi.audience import Visibility
from fedi.services.tv import episode_code
from imports.sources import sources
from moviebuff.sensitive import Category, without_kinds
from moviebuff.service_tiles import logo_of
from moviebuff.version import running_version
from movies.models import Movie, Watched
from tv.models import TvShow, TvWatch

# Drawn from the best ten, so the same five are not in front of everybody on every visit.
FAN = 5
FAN_POOL = 10
# An average of one grade is somebody's opinion.
MIN_RATINGS = 2
ENTRIES = 4
LATELY = timedelta(days=183)
# The same for every guest: a link shared on the Fediverse brings hundreds within a minute.
KEPT_FOR = 60

WATCHED = pgettext_lazy("what a member did, before the title", "watched")
REWATCHED = pgettext_lazy("what a member did, before the title", "rewatched")
FINISHED = pgettext_lazy("what a member did, before the title", "finished")


@dataclass(frozen=True)
class RatedTitle:
    """A film or a series, with what the members here gave it."""

    title: Movie | TvShow
    average: float
    members: int


@dataclass(frozen=True)
class Entry:
    """One member's latest grade, as a row of the page draws it."""

    member: object
    title: Movie | TvShow
    rating: float
    review: str
    verb: str
    # Which part of a series, when it is not the whole of it.
    part: str
    written: datetime


@dataclass(frozen=True)
class Service:
    """One service in the row MovieBuff works with."""

    key: str
    name: str
    line: str

    @property
    def logo(self) -> str:
        return logo_of(self.key)


def _shown_members(prefix: str = "user__") -> Q:
    """The members a stranger may be shown: in good standing, and willing to be found."""
    return Q(
        **{
            f"{prefix}is_active": True,
            f"{prefix}userprofile__restriction": "",
            f"{prefix}userprofile__fedi_discoverable": True,
        }
    )


def _public_grades(model) -> QuerySet:
    return model.objects.filter(
        _shown_members(), visibility=Visibility.PUBLIC, rating__isnull=False
    )


def _current(grades: QuerySet, subject: str) -> QuerySet:
    """Each member's last grade of each subject: a rewatch is a second opinion, not a vote."""
    later = grades.filter(
        user=OuterRef("user"), **{subject: OuterRef(subject)}, pk__gt=OuterRef("pk")
    )
    return grades.filter(**{f"{subject}__isnull": False}).exclude(Exists(later))


def _ranked(model, subject: str) -> list[RatedTitle]:
    # Grouped from the grades, never the catalogue, which holds every title anybody looked up.
    rows = (
        without_kinds(_current(_public_grades(model), subject), Category.values, (subject,))
        .exclude(**{f"{subject}__tmdb_poster_path": ""})
        .values(subject)
        .annotate(members=Count("pk"), average=Avg("rating"))
        .filter(members__gte=MIN_RATINGS)
        .order_by("-average", "-members", subject)[:FAN_POOL]
    )
    rows = list(rows)
    titles = model._meta.get_field(subject).related_model.objects.in_bulk(
        [row[subject] for row in rows]
    )
    return [
        RatedTitle(title=titles[row[subject]], average=row["average"], members=row["members"])
        for row in rows
    ]


def rated_pool() -> list[RatedTitle]:
    """Return the best rated titles, best first.

    A series is ranked on the grades given to the whole series, never to a season of it.
    """
    pool = _ranked(Watched, "movie") + _ranked(TvWatch, "show")
    pool.sort(key=lambda rated: (-rated.average, -rated.members))
    return pool[:FAN_POOL]


def highest_rated(
    pool: list[RatedTitle], pick: Callable[[list, int], list] = random.sample
) -> list[RatedTitle]:
    """Return five titles of the pool in the fan's order, the best in front, or none."""
    if len(pool) < FAN:
        return []
    best = sorted(pick(pool, FAN), key=lambda rated: (-rated.average, -rated.members))
    return [best[3], best[1], best[0], best[2], best[4]]


def _latest_per_member(rows: QuerySet) -> QuerySet:
    # Kept in the shared cache: nothing a stranger may not read.
    return (
        rows.filter(
            _shown_members(),
            visibility=Visibility.PUBLIC,
            rating__isnull=False,
            spoiler=False,
            graded_at__gte=timezone.now() - LATELY,
        )
        # What an import or a catch-up wrote was not graded lately: left out, as the feed does.
        .exclude(activity__backfilled=True)
        .order_by("user", "-graded_at", "-pk")
        .distinct("user")
        .defer("user__password", "user__email", "user__userprofile__calendar_token")
    )


def _movie_entries() -> list[Entry]:
    # Said only of a viewing a stranger may know of.
    earlier = Watched.objects.filter(
        user=OuterRef("user"),
        movie=OuterRef("movie"),
        visibility=Visibility.PUBLIC,
        watched_date__lt=OuterRef("watched_date"),
    )
    rows = (
        _latest_per_member(without_kinds(Watched.objects.all(), Category.values))
        .exclude(movie__tmdb_poster_path="")
        .annotate(rewatch=Exists(earlier))
        .select_related("user__userprofile", "movie")
    )
    return [
        Entry(
            member=row.user,
            title=row.movie,
            rating=row.rating,
            review=row.review,
            verb=REWATCHED if row.rewatch else WATCHED,
            part="",
            written=row.graded_at,
        )
        for row in rows
    ]


def _tv_entries() -> list[Entry]:
    with_poster = (
        Q(show__tmdb_poster_path__gt="")
        | Q(season__show__tmdb_poster_path__gt="")
        | Q(episode__season__show__tmdb_poster_path__gt="")
    )
    rows = _latest_per_member(
        without_kinds(
            TvWatch.objects.filter(with_poster),
            Category.values,
            ("show", "season__show", "episode__season__show"),
        )
    ).select_related("user__userprofile", "show", "season__show", "episode__season__show")
    entries = []
    for row in rows:
        if row.episode is not None:
            show = row.episode.season.show
            part = episode_code(row.episode.season.season_number, row.episode.episode_number)
            verb = WATCHED
        elif row.season is not None:
            show, part, verb = row.season.show, row.season.label, FINISHED
        else:
            show, part, verb = row.show, "", FINISHED
        entries.append(
            Entry(
                member=row.user,
                title=show,
                rating=row.rating,
                review=row.review,
                verb=verb,
                part=part,
                written=row.graded_at,
            )
        )
    return entries


def rated_by_members() -> tuple[Entry, list[Entry]] | None:
    """Return the grade set apart and the rows under it, or ``None`` when too few.

    One per member, no spoiler; the one set apart is the newest with a review, if any has one.
    """
    newest: dict[int, Entry] = {}
    for entry in _movie_entries() + _tv_entries():
        held = newest.get(entry.member.pk)
        if held is None or entry.written > held.written:
            newest[entry.member.pk] = entry
    entries = sorted(newest.values(), key=lambda entry: entry.written, reverse=True)[:ENTRIES]
    if len(entries) < ENTRIES:
        return None
    featured = next((entry for entry in entries if entry.review.strip()), entries[0])
    return featured, [entry for entry in entries if entry is not featured]


def services() -> list[Service]:
    """Return the services the import sources and media servers know."""
    imported = {}
    for source in sources():
        imported.setdefault(source.service_key, str(source.label))
    live = {key: str(service.name) for key, service in KNOWN.items()}
    shipped = []
    for key in [*imported, *(key for key in live if key not in imported)]:
        if key in imported and key in live:
            line = pgettext_lazy("how a service works with MovieBuff", "Import, live")
        elif key in imported:
            line = pgettext_lazy("how a service works with MovieBuff", "Import")
        else:
            line = pgettext_lazy("how a service works with MovieBuff", "Live")
        shipped.append(Service(key=key, name=imported.get(key) or live[key], line=line))
    return shipped


def home(request):
    # The installed app starts at "/": open on the feed, not on the member's own page.
    if request.user.is_authenticated:
        return redirect("subscribed_timeline")
    pool, rated = cache.get_or_set(
        f"landing:{running_version()}:{get_language()}",
        lambda: (rated_pool(), rated_by_members()),
        KEPT_FOR,
    )
    context = {
        "fan": highest_rated(pool),
        "services": services(),
        "featured": rated[0] if rated else None,
        "rows": rated[1] if rated else [],
        "dev_server_notice": settings.DEV_SERVER_NOTICE,
    }
    return render(request, "moviebuff/landing.html", context)
