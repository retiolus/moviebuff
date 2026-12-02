"""Where a newcomer starts: the invitation they followed, their first page, an empty library."""

from __future__ import annotations

from datetime import timedelta

from django.contrib.auth.decorators import login_required
from django.db.models import Count, Exists, F, Max, OuterRef, Q
from django.shortcuts import render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.cache import never_cache

from connections import rows as connection_rows
from connections.models import MediaServerConnection
from fedi.audience import Visibility
from fedi.selectors import follow_panel
from imports import selectors as import_selectors
from imports.models import ImportJob
from moviebuff.sensitive import Category, without_kinds
from moviebuff.service_tiles import Tile
from movies.models import Movie, Watched, Watchlist
from tv.models import TvProgress, TvWatch, TvWatchlist
from users.invitations import inviter_of


def tiles(user) -> list[Tile]:
    """One tile per service, imports and connections alike; a linked one shows its connection."""
    merged: dict[str, Tile] = {tile.key: tile for tile in connection_rows.tiles(user)}
    for tile in import_selectors.tiles(user):
        held = merged.get(tile.key)
        if held is None:
            merged[tile.key] = tile
        elif not held.linked and tile.line:
            merged[tile.key] = Tile(key=held.key, name=held.name, line=tile.line)
    return list(merged.values())


def library_is_empty(user) -> bool:
    """Whether ``user`` has no entry, and no import or connection under way, in one query."""
    member = OuterRef("pk")
    started = [
        Watched.objects.filter(user=member),
        Watchlist.objects.live().filter(user=member),
        TvWatch.objects.filter(user=member),
        TvWatchlist.objects.live().filter(user=member),
        TvProgress.objects.live().filter(user=member),
        ImportJob.objects.filter(user=member).exclude(state__in=[ImportJob.DONE, ImportJob.FAILED]),
        MediaServerConnection.objects.filter(user=member),
    ]
    anything = Q()
    for rows in started:
        anything |= Q(Exists(rows))
    return not type(user).objects.filter(pk=user.pk).filter(anything).exists()


POSTERS = 5
LATELY = timedelta(days=365)


def invitation_posters(inviter) -> list[Movie]:
    """Return the inviter's last public movies, or else those most seen here lately, never a mix."""
    # Shown to strangers, so never a sensitive title.
    public = without_kinds(
        Watched.objects.filter(visibility=Visibility.PUBLIC, movie__tmdb_poster_path__gt=""),
        Category.values,
    )
    # Dated by the viewings the page may show, never by a private one.
    shown = Q(
        watched__user=inviter,
        watched__visibility=Visibility.PUBLIC,
        watched__removed_at__isnull=True,
    )
    theirs = list(
        Movie.objects.filter(pk__in=public.filter(user=inviter).values("movie"))
        .annotate(last=Max("watched__watched_date", filter=shown))
        .order_by(F("last").desc(nulls_last=True), "-pk")[:POSTERS]
    )
    if len(theirs) == POSTERS:
        return theirs
    lately = public.filter(
        watched_date__gte=timezone.now() - LATELY,
        user__is_active=True,
        user__userprofile__restriction="",
    )
    return list(
        Movie.objects.filter(pk__in=lately.values("movie"))
        # Counted by people: one member's rewatches must not choose what strangers see.
        .annotate(seen=Count("watched__user", filter=Q(watched__in=lately), distinct=True))
        .order_by("-seen", "-pk")[:POSTERS]
    )


@never_cache
@login_required
def welcome(request):
    """The page a member lands on after their first sign-in, and may come back to."""
    context = {"tiles": tiles(request.user)}
    inviter = inviter_of(request.user)
    if inviter is not None:
        context["inviter"] = inviter
        context["follow"] = follow_panel(
            request.user,
            inviter.fediactor.actor_id,
            follow_url=reverse("follow_user", args=[inviter.username]),
            unfollow_url=reverse("unfollow_user", args=[inviter.username]),
            state_url=reverse("follow_state_user", args=[inviter.username]),
            handle=f"@{inviter.username}",
            next_url=reverse("welcome"),
        )
    return render(request, "moviebuff/welcome.html", context)
