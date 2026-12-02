"""Sensitive titles as a reader meets them: hidden, behind a warning, or shown.

The server treats each kind (``moviebuff.sensitive``); a member may change what it does not hide.
Whoever made an entry always sees it as it is.
"""

from __future__ import annotations

from django.contrib.auth.models import AbstractBaseUser, AnonymousUser
from django.db.models import F, Q, QuerySet
from django.db.models.functions import Coalesce
from django.http import HttpResponse
from django.shortcuts import render
from django.utils.translation import gettext_lazy as _

from moviebuff.sensitive import DEFAULTS, Category, Treatment, strictest, without_kinds
from movies.models import CatalogueSettings, Movie, Watched, Watchlist
from tv.models import TvProgress, TvWatch, TvWatchlist

# Where rows reach the title that carries the kinds: a film's entries, or posts and list entries.
MOVIE_PATHS = ("movie",)
TITLE_PATHS = ("movie", "show")

# The kinds of the title a post or a list line is filed under, for ``values()``.
TITLE_KINDS = Coalesce(F("movie__sensitive_categories"), F("show__sensitive_categories"))

# Why an import or a media server left a title unplaced.
NOT_SHOWN = _("Titles of this kind are hidden here.")

Viewer = AbstractBaseUser | AnonymousUser | None


def server_treatments() -> dict[str, str]:
    """How this server treats each kind, its moderators' choice over the defaults."""
    row = CatalogueSettings.objects.filter(pk=1).first()
    chosen = row.sensitive_titles if row else {}
    return {
        kind: chosen.get(kind) if chosen.get(kind) in Treatment.values else default
        for kind, default in DEFAULTS.items()
    }


def treatments_for(viewer: Viewer) -> dict[str, str]:
    """How ``viewer`` meets each kind: the server's, changed by the member where not hidden.

    Kept on the viewer for the request, so a page asks the server's choice once.
    """
    kept = getattr(viewer, "_sensitive_treatments", None)
    if kept is not None:
        return kept
    treatments = server_treatments()
    own = getattr(getattr(viewer, "userprofile", None), "sensitive_titles", None) or {}
    for kind, treatment in treatments.items():
        if treatment != Treatment.HIDDEN and own.get(kind) in Treatment.values:
            treatments[kind] = own[kind]
    if viewer is not None:
        viewer._sensitive_treatments = treatments
    return treatments


def hidden_categories(viewer: Viewer) -> list[str]:
    treatments = treatments_for(viewer)
    return [kind for kind, treatment in treatments.items() if treatment == Treatment.HIDDEN]


def categories_of(title) -> list[str]:
    """The kinds of a title, or of the title an entry, a post or a list line is about."""
    title = (
        getattr(title, "movie", None)
        or getattr(title, "subject", None)
        or getattr(title, "show", None)
        or title
    )
    return getattr(getattr(title, "show", title), "sensitive_categories", None) or []


def is_explicit(title) -> bool:
    """Whether TMDB flags the title adult: what never goes out public."""
    return Category.PORNOGRAPHY in categories_of(title)


def _treatment(viewer: Viewer, kinds, owner) -> str:
    if not kinds or (owner is not None and viewer == owner):
        return Treatment.SHOWN
    treatments = treatments_for(viewer)
    return strictest(treatments.get(kind, Treatment.SHOWN) for kind in kinds)


def warning_among(viewer: Viewer, kinds, *, owner=None) -> str:
    """The name of the kind of ``kinds`` a warning covers a title with for ``viewer``, or ``""``."""
    if _treatment(viewer, kinds, owner) != Treatment.WARNING:
        return ""
    treatments = treatments_for(viewer)
    return str(next(Category(k).label for k in kinds if treatments.get(k) == Treatment.WARNING))


def treatment_of(viewer: Viewer, title, *, owner=None) -> str:
    """How ``viewer`` meets ``title``, or an entry of ``owner``'s about it."""
    return _treatment(viewer, categories_of(title), owner)


def shown_to(viewer: Viewer, title, *, owner=None) -> bool:
    return treatment_of(viewer, title, owner=owner) != Treatment.HIDDEN


def warning_for(viewer: Viewer, title, *, owner=None) -> str:
    """The name of the kind a warning covers ``title`` with for ``viewer``, or ``""``."""
    return warning_among(viewer, categories_of(title), owner=owner)


def without_hidden(
    rows: QuerySet, viewer: Viewer, paths=MOVIE_PATHS, *, owner="", also=()
) -> QuerySet:
    """``rows`` without those whose title, reached by one of ``paths``, is hidden from ``viewer``.

    ``owner`` is the field naming whose rows they are: the viewer's own stay. ``also`` hides more.
    """
    hidden = [*hidden_categories(viewer), *also]
    if not hidden:
        return rows
    mine = (
        Q(**{owner: viewer}) if owner and viewer is not None and viewer.is_authenticated else None
    )
    return without_kinds(rows, hidden, paths, unless=mine)


def warned(cards: list[dict], viewer: Viewer, *, owner=None) -> list[dict]:
    """Shelf ``cards`` without the hidden ones, the others with their ``poster_warning``."""
    kept = []
    for card in cards:
        kinds = card.get("categories") or []
        if _treatment(viewer, kinds, owner) != Treatment.HIDDEN:
            card["poster_warning"] = warning_among(viewer, kinds, owner=owner)
            kept.append(card)
    return kept


def hit_categories(hit: dict) -> list[str]:
    """The kinds a TMDB search hit says of itself: its flag alone (:func:`warned_hits`)."""
    return [Category.PORNOGRAPHY.value] if hit.get("adult") else []


def warned_hits(cards: list[dict], viewer: Viewer) -> list:
    """Search ``cards`` as ``viewer`` may meet them, by what this server holds of each title.

    Cards of another kind than ``movie`` or ``tv`` (people) pass as they are.
    """
    from tv.models import TvShow

    for kind, model in (("movie", Movie), ("tv", TvShow)):
        numbers = [card["tmdb_id"] for card in cards if card["kind"] == kind]
        held = dict(
            model.objects.filter(tmdb_id__in=numbers).values_list("tmdb_id", "sensitive_categories")
        )
        for card in cards:
            if card["kind"] == kind and held.get(card["tmdb_id"]):
                card["categories"] = held[card["tmdb_id"]]
    titles = [card for card in cards if card["kind"] in ("movie", "tv")]
    kept = {id(card) for card in warned(titles, viewer)}
    return [card for card in cards if card["kind"] not in ("movie", "tv") or id(card) in kept]


def hidden_posts(note_ids, viewer: Viewer) -> set[str]:
    """Of the posts held at those addresses, the ones about a title hidden from ``viewer``."""
    from fedi.models import FediActivity, FediRemoteActivity

    hidden = hidden_categories(viewer)
    if not hidden or not note_ids:
        return set()
    found = set()
    for model, owner in ((FediRemoteActivity, ""), (FediActivity, "actor__user")):
        rows = model.objects.filter(object_id__in=note_ids)
        kept = without_hidden(rows, viewer, TITLE_PATHS, owner=owner).values("pk")
        found |= set(rows.exclude(pk__in=kept).values_list("object_id", flat=True))
    return found


def warn_posts(cards: list[dict], viewer: Viewer) -> None:
    """Set ``poster_warning`` on each post card, by the title its note is filed under here."""
    from fedi.models import FediActivity, FediRemoteActivity
    from fedi.services.topic import CARRIES_A_POST

    notes = {card.get("note_id") for card in cards if card} - {None, ""}
    filed = {}
    for model in (FediRemoteActivity, FediActivity):
        # The posts, never a boost of one; the newest row last, so it is the one kept.
        rows = (
            model.objects.filter(object_id__in=notes, type__in=CARRIES_A_POST)
            .exclude(**({"deleted_at__isnull": False} if model is FediActivity else {}))
            .annotate(kinds=TITLE_KINDS)
            .order_by("pk")
        )
        # Whoever wrote a post of ours meets it as it is.
        author = "actor__user_id" if model is FediActivity else "pk"
        for note_id, kinds, by in rows.values_list("object_id", "kinds", author):
            filed[note_id] = [] if model is FediActivity and by == viewer.pk else kinds
    for card in cards:
        if card:
            card["poster_warning"] = warning_among(viewer, filed.get(card.get("note_id")))


def _keeps_an_entry(user: Viewer, title) -> bool:
    if isinstance(title, Movie):
        return (
            Watched.objects.filter(user=user, movie=title).exists()
            or Watchlist.objects.live().filter(user=user, movie=title).exists()
        )
    show = getattr(title, "show", title)
    on_show = Q(show=show) | Q(season__show=show)
    return (
        TvWatch.objects.filter(on_show | Q(episode__season__show=show), user=user).exists()
        or TvWatchlist.objects.live().filter(on_show, user=user).exists()
        or TvProgress.objects.filter(on_show, user=user).exists()
    )


def title_kept_from(viewer: Viewer, title) -> bool:
    """Whether ``title``'s pages are kept from ``viewer``, who may keep an entry on it."""
    if shown_to(viewer, title):
        return False
    return viewer is None or not viewer.is_authenticated or not _keeps_an_entry(viewer, title)


def hidden_title(request, title) -> HttpResponse:
    """The page a hidden title's address opens: its kinds, and where a member may change that."""
    server = server_treatments()
    kinds = [Category(kind) for kind in categories_of(title)]
    return render(
        request,
        "moviebuff/hidden_title.html",
        {
            "kinds": [kind.label for kind in kinds],
            "may_choose": request.user.is_authenticated
            and all(server[kind] != Treatment.HIDDEN for kind in kinds),
        },
        status=404,
    )
