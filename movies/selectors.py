"""Read queries about movies, viewings and reviews."""

from django.db.models import Avg, Count, F, OuterRef, Subquery

from fedi.models import FediRemoteReview

from .models import (
    PROVIDER_IMDB,
    PROVIDER_TMDB,
    Movie,
    MovieExternalId,
    Watched,
)


def resolve_movie(provider, value):
    """Return the film an external reference names, or ``None``.

    The movie half of :func:`tv.selectors.resolve_subject`, and the same rule:
    the canonical anchors are matched on the row itself, every other id is read
    from :class:`~movies.models.MovieExternalId`.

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
    external = (
        MovieExternalId.objects.filter(provider=provider, value=value)
        .select_related("movie")
        .first()
    )
    return external.movie if external is not None else None


def _latest_entry_per(field, **filters):
    """Return a subquery picking each group's most recent viewing."""
    return Subquery(
        Watched.objects.filter(**filters, **{field: OuterRef(field)})
        .order_by('-watched_date', '-pk')
        .values('pk')[:1]
    )


def member_rating(movie):
    """Return the average rating members gave ``movie`` and how many rated it.

    A member who logged the same movie three times counts once, with the rating
    they gave it most recently.
    """
    latest_rated = _latest_entry_per('user', movie=movie, rating__isnull=False)
    stats = Watched.objects.filter(
        movie=movie, rating__isnull=False, pk=latest_rated
    ).aggregate(average=Avg('rating'), count=Count('rating'))
    return stats['average'], stats['count']


def movie_reviews(movie, exclude_user=None):
    """Return the reviews written about ``movie``, most recent first."""
    reviews = (
        Watched.objects.filter(movie=movie)
        .exclude(review='')
        .select_related('user', 'user__userprofile')
    )
    if exclude_user is not None:
        reviews = reviews.exclude(user=exclude_user)
    return reviews


def movie_diary(movie, user):
    """Return everything ``user`` logged about ``movie``, most recent first."""
    return Watched.objects.filter(movie=movie, user=user)


def logged_entry(movie, user):
    """Return the entry the interface treats as this member's log of ``movie``.

    The model records one entry per viewing, but the interface offers a single
    log per movie, so a member who already has one edits it instead of adding
    another. Entries expanded from an old rewatch counter carry neither a
    rating nor a review; the one that carries something wins over them.
    """
    entries = movie_diary(movie, user)
    return entries.exclude(rating__isnull=True, review='').first() or entries.first()


def _latest_remote_per_actor(movie):
    """Return a subquery picking each peer account's most recent graded viewing."""
    return Subquery(
        FediRemoteReview.objects.filter(
            movie=movie,
            rating__isnull=False,
            remote_actor=OuterRef('remote_actor'),
        )
        # A note without a published date sorts last rather than winning by
        # default, which is what a NULL does in a plain descending order.
        .order_by(F('published').desc(nulls_last=True), '-pk')
        .values('pk')[:1]
    )


def federated_reviews(movie):
    """Return the viewings peers published about ``movie``, most recent first.

    A grade with nothing written under it still shows. Unlike a member here,
    whose ratings are readable from their own diary, a peer's account leaves no
    other trace on this server: counting it into an average without ever saying
    who gave it would be the only thing this page said about them.
    """
    return FediRemoteReview.objects.filter(movie=movie).select_related(
        'remote_actor'
    )


def federated_rating(movie):
    """Return the average grade peers gave ``movie`` and how many gave one.

    Counted like the local one: an account that logged the movie twice counts
    once, with the grade it gave most recently. It only covers what reached this
    server — accounts nobody here follows are not in it.
    """
    stats = FediRemoteReview.objects.filter(
        movie=movie, rating__isnull=False, pk=_latest_remote_per_actor(movie)
    ).aggregate(average=Avg('rating'), count=Count('rating'))
    return stats['average'], stats['count']


def watched_movies(user):
    """Return one entry per movie ``user`` has logged, most recently watched first."""
    return (
        Watched.objects.filter(user=user, pk=_latest_entry_per('movie', user=user))
        .select_related('movie')
    )
