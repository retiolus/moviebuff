"""Where a newcomer starts: the page after their first sign-in, and an empty library."""

from __future__ import annotations

from django.contrib.auth.decorators import login_required
from django.db.models import Exists, OuterRef, Q
from django.shortcuts import render
from django.views.decorators.cache import never_cache

from connections import rows as connection_rows
from connections.models import MediaServerConnection
from imports import selectors as import_selectors
from imports.models import ImportJob
from moviebuff.service_tiles import Tile
from movies.models import Watched, Watchlist
from tv.models import TvProgress, TvWatch, TvWatchlist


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


@never_cache
@login_required
def welcome(request):
    """The page a member lands on after their first sign-in, and may come back to."""
    return render(request, "moviebuff/welcome.html", {"tiles": tiles(request.user)})
