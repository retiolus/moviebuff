"""Read queries about movies, viewings and reviews."""

from django.db.models import Avg, Count, F, OuterRef, Subquery
from django.utils import timezone

from fedi.audience import OPEN_VISIBILITIES, PUBLIC_AUDIENCE
from fedi.models import FediRemoteReview
from fedi.services.accounts import without_removed
from fedi.services.blocks import unseen_by
from moviebuff.catalogues import SOURCE_PEER
from moviebuff.shelf_rows import asks_before_retracting
from moviebuff.viewing_dates import NEWEST_FIRST, OLDEST_FIRST, recency
from moviebuff.viewings import grade_holder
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

    The movie half of :func:`tv.selectors.resolve_subject`, and the same rule:
    the canonical anchors are matched on the row itself, every other id is read
    from :class:`~movies.models.MovieExternalId`. ``believe_peers`` off leaves
    out an id only another server paired, first claim standing.

    Pure database work — it never reaches the network. A caller that first has to
    fetch and catalogue an unknown film does that off the request cycle and calls
    this once the row exists.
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
        # The one anchor without a uniqueness guard behind it: ``imdb_id`` holds
        # a mix of null and empty string across rows catalogued before it was
        # read, so constraining it needs its own cleanup. ``.first()`` under the
        # model's ordering is a deterministic tie-break until then.
        return Movie.objects.filter(imdb_id=value).first()
    externals = MovieExternalId.objects.filter(provider=provider, value=value)
    if not believe_peers:
        externals = externals.exclude(source=SOURCE_PEER)
    external = externals.select_related("movie").first()
    return external.movie if external is not None else None


def _latest_entry_per(field, **filters):
    """Return a subquery picking each group's most recent viewing."""
    return Subquery(
        Watched.objects.filter(**filters, **{field: OuterRef(field)})
        .order_by(*NEWEST_FIRST)
        .values("pk")[:1]
    )


def member_rating(movie):
    """Return the average rating members gave ``movie`` and how many rated it.

    A member who logged the same movie three times counts once, with the rating
    they gave it most recently. Only grades anyone may read are counted: a
    figure everyone sees would otherwise give away, by difference, a grade kept
    to followers or to oneself. None by a member the moderators keep away, as
    in the peers' figure (:func:`federated_rating`).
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
        .select_related("user", "user__userprofile")
    )
    if exclude_user is not None:
        reviews = reviews.exclude(user=exclude_user)
    return reviews


def movie_diary(movie, user):
    """Return everything ``user`` logged about ``movie``, most recent first."""
    return Watched.objects.filter(movie=movie, user=user)


def has_come_out(movie) -> bool:
    """Whether anybody can have seen ``movie`` yet: once any date known for it has passed.

    Its main release, a digital or a physical one, or its release in any country:
    somebody who saw it at a festival abroad or on a streaming service is not
    turned away because the main date is still ahead. A film the catalogue dates
    nowhere counts as out, as a series does — refusing on an absence would lock
    members out of everything TMDB happens to date badly.
    """
    today = timezone.localdate()
    days = [
        movie.release_date,
        movie.digital_release_date,
        movie.physical_release_date,
    ]
    known = [day for day in days if day is not None]
    if any(day <= today for day in known) or movie.releases.filter(day__lte=today).exists():
        return True
    return not known and not movie.releases.exists()


def logged_entry(movie, user):
    """Return the entry the interface treats as this member's log of ``movie``.

    The model records one entry per viewing, but the interface offers a single
    log per movie, so a member who already has one edits it instead of adding
    another: the one holding the film's one rating and one review, else the first.
    """
    return grade_holder(movie_diary(movie, user))


def _latest_remote_per_actor(movie):
    """Return a subquery picking each peer account's most recent graded viewing."""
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
        # A note without a published date sorts last rather than winning by
        # default, which is what a NULL does in a plain descending order.
        .order_by(F("published").desc(nulls_last=True), "-pk")
        .values("pk")[:1]
    )


def federated_reviews(movie, *, viewer):
    """Return the reviews peers published about ``movie``, most recent first.

    Held to the rule :func:`movie_reviews` holds members to: a review is
    something written. A note carrying nothing but a grade is a rating, and the
    page already says it where it says ratings — in the peers' average. Public
    ones only: a film's page is read by anyone, and a review written for its
    author's followers reached this server for them. None by an account kept
    from ``viewer``, nor read off a post a moderator removed.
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

    Counted like the local one: an account that logged the movie twice counts
    once, with the grade it gave most recently. It only covers what reached this
    server — accounts nobody here follows are not in it.
    """
    graded = FediRemoteReview.objects.filter(
        movie=movie,
        rating__isnull=False,
        audience=PUBLIC_AUDIENCE,
        pk=_latest_remote_per_actor(movie),
    )
    # A figure everyone reads: what a server kept away graded is left out of it,
    # as it is out of everything shown to whoever is not following them.
    graded = unseen_by(graded, None, "remote_actor__id", widely=True)
    stats = graded.aggregate(average=Avg("rating"), count=Count("rating"))
    return stats["average"], stats["count"]


def movie_history(movie, user):
    """Return everything ``user`` did about ``movie``, newest first.

    The panel above it says where the movie stands — seen, on the list, graded.
    This says how it got there: one row per thing that happened, the latest on
    top, each one something the reader can open or take back on its own.

    Two tables answer that question and no queryset spans both, so the rows are
    flattened to what the page needs rather than handed over as models. A row
    without ``note_url`` is one whose action was never published, or was
    published before this server kept the address.

    ``kind`` says which table the row came from and so which controls it offers;
    ``state`` says what it claims about the film, and the two happen to coincide
    here. They do not for a series — see :func:`tv.selectors.subject_history` —
    and the component both pages draw reads the second.
    """
    rows = [
        {
            "kind": "watched",
            "state": "watched",
            "id": entry.id,
            "when": entry.watched_date,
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
            "rating": None,
            "review": "",
            "note_url": entry.ap_object_id,
            "removed": entry.removed_at,
            "asks": asks_before_retracting(entry),
        }
        for entry in Watchlist.objects.filter(movie=movie, user=user)
    ]
    # Newest first, as on a series' page. Two things can land on the same day;
    # the kind settles it, so the order is the same on every page load.
    rows.sort(key=lambda row: (recency(row["when"]), row["kind"], row["id"]), reverse=True)
    return rows


def watched_movies(user, visible: tuple[str, ...] | None = None):
    """Return one entry per movie ``user`` has logged, latest viewing first, with its ``grade``.

    ``visible`` keeps the viewings of those visibilities — see
    :func:`moviebuff.visibility.visible_to` — and every one when ``None``.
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


def releases_between(movie_ids, country, start, end):
    """Every dated release of these films in one country, within a window.

    One query for a whole shelf. The film is joined in because the entry drawn
    from each row needs its title and its poster, and a query per row is what a
    calendar of two hundred days would otherwise be.
    """
    if not movie_ids:
        return []
    return list(
        MovieRelease.objects.filter(
            movie_id__in=movie_ids, country=country, day__gte=start, day__lte=end
        ).select_related("movie")
    )


def films_dated_in(movie_ids, country):
    """Which of these films this server holds any date for, in one country.

    Asked apart from the window, and that is the whole point of it: a film whose
    French opening was last March has a row, just not one inside the month being
    read, and reading "no row here" as "nothing known here" would draw its
    worldwide date under a French flag.
    """
    if not movie_ids:
        return set()
    return set(
        MovieRelease.objects.filter(movie_id__in=movie_ids, country=country)
        .values_list("movie_id", flat=True)
        .distinct()
    )
