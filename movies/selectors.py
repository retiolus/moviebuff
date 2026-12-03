from django.db.models import Avg, Count, F, OuterRef, Subquery

from fedi.audience import OPEN_VISIBILITIES, PUBLIC_AUDIENCE
from fedi.models import FediRemoteReview
from fedi.services.accounts import without_removed
from fedi.services.blocks import unseen_by
from moviebuff.catalogues import SOURCE_PEER
from moviebuff.shelf_rows import asks_before_retracting
from moviebuff.viewing_dates import NEWEST_FIRST, OLDEST_FIRST, recency
from moviebuff.viewings import grade_holder, logging_horizon
from moviebuff.visibility import readable

from .models import (
    PROVIDER_IMDB,
    PROVIDER_TMDB,
    Movie,
    MovieExternalId,
    MovieRelease,
    Watched,
    Watchlist,
)


def resolve_movie(provider, value, *, believe_peers: bool = True):
    """Return the film an external reference names, or ``None``.

    ``believe_peers`` off leaves out an id only a peer paired. Database only, never the network.
    """
    if not provider or value in (None, ""):
        return None
    value = str(value)
    if provider == PROVIDER_TMDB:
        try:
            number = int(value)
        except (TypeError, ValueError):
            return None
        return Movie.objects.filter(tmdb_id=number).first()
    if provider == PROVIDER_IMDB:
        # ``imdb_id`` holds a mix of null and empty string, so it has no uniqueness guard:
        # ``.first()`` under the model's ordering breaks the tie.
        return Movie.objects.filter(imdb_id=value).first()
    externals = MovieExternalId.objects.filter(provider=provider, value=value)
    if not believe_peers:
        externals = externals.exclude(source=SOURCE_PEER)
    external = externals.select_related("movie").first()
    return external.movie if external is not None else None


def _latest_entry_per(field, **filters):
    return Subquery(
        Watched.objects.filter(**filters, **{field: OuterRef(field)})
        .order_by(*NEWEST_FIRST)
        .values("pk")[:1]
    )


def member_rating(movie):
    """Return the average rating members gave ``movie`` and how many rated it.

    Only readable grades: a public figure would reveal a followers-only one by difference.
    """
    latest_rated = _latest_entry_per(
        "user", movie=movie, rating__isnull=False, visibility__in=OPEN_VISIBILITIES
    )
    graded = unseen_by(
        Watched.objects.filter(movie=movie, rating__isnull=False, pk=latest_rated),
        None,
        "user__fediactor__actor_id",
        widely=True,
    )
    stats = graded.aggregate(average=Avg("rating"), count=Count("rating"))
    return stats["average"], stats["count"]


def movie_reviews(movie, exclude_user=None, *, viewer):
    """Return the reviews written about ``movie`` that ``viewer`` may read, most recent first.

    None by an account kept from ``viewer`` (:func:`fedi.services.blocks.unseen_by`).
    """
    reviews = (
        unseen_by(
            Watched.objects.filter(readable(viewer), movie=movie),
            viewer,
            "user__fediactor__actor_id",
        )
        .exclude(review="")
        .select_related("user", "user__userprofile", "activity")
    )
    if exclude_user is not None:
        reviews = reviews.exclude(user=exclude_user)
    return reviews


def movie_diary(movie, user):
    return Watched.objects.filter(movie=movie, user=user)


def may_be_logged(movie) -> bool:
    """Whether ``movie`` may be logged: any date known for it, in any country, is close enough.

    See :func:`moviebuff.viewings.logging_horizon`; a film dated nowhere may be, as a series may.
    """
    horizon = logging_horizon()
    days = [
        movie.release_date,
        movie.digital_release_date,
        movie.physical_release_date,
        movie.first_shown_date,
    ]
    known = [day for day in days if day is not None]
    if any(day <= horizon for day in known) or movie.releases.filter(day__lte=horizon).exists():
        return True
    return not known and not movie.releases.exists()


def logged_entry(movie, user):
    """Return the entry the interface treats as this member's log of ``movie``.

    One log per movie: the one holding the film's rating and review, else the first.
    """
    return grade_holder(movie_diary(movie, user))


def _latest_remote_per_actor(movie):
    return Subquery(
        without_removed(
            FediRemoteReview.objects.filter(
                movie=movie,
                rating__isnull=False,
                remote_actor=OuterRef("remote_actor"),
                audience=PUBLIC_AUDIENCE,
            ),
            "ap_id",
            as_minted=True,
        )
        # A note without a published date sorts last, not first as a NULL does descending.
        .order_by(F("published").desc(nulls_last=True), "-pk")
        .values("pk")[:1]
    )


def federated_reviews(movie, *, viewer):
    """Return the reviews peers published about ``movie``, most recent first.

    A grade alone is a rating, not a review. Public only: followers-only ones were sent for others.
    """
    return (
        unseen_by(
            without_removed(
                FediRemoteReview.objects.filter(movie=movie, audience=PUBLIC_AUDIENCE),
                "ap_id",
                as_minted=True,
            ),
            viewer,
            "remote_actor__id",
        )
        .exclude(review="")
        .select_related("remote_actor")
    )


def federated_rating(movie):
    """Return the average grade peers gave ``movie`` and how many gave one.

    Counted like the local one; only what reached this server.
    """
    graded = FediRemoteReview.objects.filter(
        movie=movie,
        rating__isnull=False,
        audience=PUBLIC_AUDIENCE,
        pk=_latest_remote_per_actor(movie),
    )
    # A figure everyone reads: what a server kept away graded is left out.
    graded = unseen_by(graded, None, "remote_actor__id", widely=True)
    stats = graded.aggregate(average=Avg("rating"), count=Count("rating"))
    return stats["average"], stats["count"]


def movie_history(movie, user):
    """Return everything ``user`` did about ``movie``, newest first.

    ``kind`` names the table a row came from and so its controls; ``state`` is the shelf it claims.
    """
    rows = [
        {
            "kind": "watched",
            "state": "watched",
            "id": entry.id,
            "when": entry.watched_date,
            "day": entry.watched_day,
            "precision": entry.watched_precision,
            "rating": entry.rating,
            "review": entry.review,
            "note_url": entry.ap_object_id,
            "removed": entry.removed_at,
            "asks": asks_before_retracting(entry),
        }
        for entry in Watched.all_viewings.filter(movie=movie, user=user).order_by(*NEWEST_FIRST)
    ]
    rows += [
        {
            "kind": "watchlist",
            "state": "watchlist",
            "id": entry.id,
            "when": entry.added_date,
            "day": entry.added_date,
            "rating": None,
            "review": "",
            "note_url": entry.ap_object_id,
            "removed": entry.removed_at,
            "asks": asks_before_retracting(entry),
        }
        for entry in Watchlist.objects.filter(movie=movie, user=user)
    ]
    # Newest first; two things on one day are settled by kind, so the order is stable.
    rows.sort(key=lambda row: (recency(row["when"]), row["kind"], row["id"]), reverse=True)
    return rows


def watched_movies(user, visible: tuple[str, ...] | None = None):
    """Return one entry per movie ``user`` has logged, latest viewing first, with its ``grade``.

    ``visible``: see :func:`moviebuff.visibility.visible_to`; all viewings if ``None``.
    """
    kept = {} if visible is None else {"visibility__in": visible}
    graded = Watched.objects.filter(
        user=user, movie=OuterRef("movie"), rating__isnull=False, **kept
    ).order_by(*OLDEST_FIRST)
    return (
        Watched.objects.filter(user=user, pk=_latest_entry_per("movie", user=user, **kept))
        .annotate(grade=Subquery(graded.values("rating")[:1]))
        .select_related("movie")
    )


def unseen_on_watchlist(user):
    """Map each film on ``user``'s watchlist they have never logged to the film."""
    films = {
        row.movie_id: row.movie
        for row in Watchlist.objects.live().filter(user=user).select_related("movie")
    }
    seen = Watched.objects.filter(user=user, movie_id__in=films).values_list("movie_id", flat=True)
    for movie_id in seen:
        films.pop(movie_id, None)
    return films


def releases_between(movie_ids, country, start, end):
    if not movie_ids:
        return []
    return list(
        MovieRelease.objects.filter(
            movie_id__in=movie_ids, country=country, day__gte=start, day__lte=end
        ).select_related("movie")
    )


def films_dated_in(movie_ids, country):
    """Which of these films this server holds any date for, in one country.

    Asked apart from the window: "no row this month" must not show the worldwide date as local.
    """
    if not movie_ids:
        return set()
    return set(
        MovieRelease.objects.filter(movie_id__in=movie_ids, country=country)
        .values_list("movie_id", flat=True)
        .distinct()
    )
