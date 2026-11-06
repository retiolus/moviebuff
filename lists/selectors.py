"""Who may read and change a list, and the lists a page shows.

Every rule about access lives here, so the list page, the profile tab and the
picker on a film cannot disagree about what somebody is allowed to see.
"""

from collections.abc import Iterable
from datetime import datetime, timedelta

from django.db.models import Count, Exists, F, OuterRef, Prefetch, Q, QuerySet
from django.urls import Resolver404, resolve, reverse
from django.utils.text import normalize_newlines

from fedi.models import FediFollowing, out_of_sight
from fedi.services.blocks import kept_apart
from fedi.services.list_notes import ListedWork, ListHeader
from fedi.utils import absolute_url
from moviebuff.shelves import movie_card, show_card, show_length
from moviebuff.visibility import follows
from movies.models import Movie
from movies.selectors import watched_movies
from tv.models import TvShow
from tv.selectors import episode_totals, member_ratings, watched_shows, watching_shows

from .models import (
    DESCRIPTION_MAX_LENGTH,
    OPEN_VISIBILITIES,
    List,
    ListEntry,
    ListMember,
    Role,
    Visibility,
)

OWNER = "owner"

# How many posters a row of lists draws.
PREVIEW_SIZE = 6


def _member(lst: List, user) -> ListMember | None:
    if not user.is_authenticated:
        return None
    return next((m for m in lst.members.all() if m.user_id == user.pk), None)


def role_of(lst: List, user) -> str | None:
    """Return ``"owner"``, ``"editor"``, ``"viewer"`` or ``None`` for ``user`` on ``lst``.

    A place given before a block between the two is not one any more, whoever
    blocked whom; lifting the block gives it back.
    """
    if not user.is_authenticated:
        return None
    if lst.owner_id == user.pk:
        return OWNER
    member = _member(lst, user)
    if member is None or blocked_between(user, lst.owner):
        return None
    return member.role


def post_address(lst: List, reader) -> str | None:
    """Return where the post ``lst`` stands in is read, if it stands and ``reader`` may read it.

    The post is addressed by the list's visibility, so whoever may read the list
    does not always read it: a list for followers shared with somebody who does
    not follow its owner, a private list shared with anybody.
    """
    if lst.fedi_note_uuid is None or lst.activity_id is None:
        return None
    if lst.visibility not in OPEN_VISIBILITIES:
        own = reader.is_authenticated and reader.pk == lst.owner_id
        follower = lst.visibility == Visibility.FOLLOWERS and follows(reader, lst.owner)
        if not own and not follower:
            return None
    return reverse("note_object", args=[lst.fedi_note_uuid])


def blocked_between(user, other) -> bool:
    """Whether either of two members of this server blocked the other."""
    actor, theirs = getattr(user, "fediactor", None), getattr(other, "fediactor", None)
    return actor is not None and theirs is not None and kept_apart(actor, theirs.actor_id)


def _given_a_place(user) -> Q:
    """The lists ``user`` is a member of, from an owner no block stands between them and."""
    given = Q(members__user=user)
    actor = getattr(user, "fediactor", None)
    if actor is None:
        return given
    return given & ~out_of_sight(actor, "owner__fediactor__actor_id", muted_too=False)


def can_view(lst: List, user) -> bool:
    """Whether ``user`` may read ``lst``.

    Anyone reads an open list. A list for followers is read by the accounts that
    follow its owner, and a private one by nobody but its owner — and, for both,
    by whoever the owner shared it with, whatever they follow. None of them by
    a member a block stands between them and the owner.
    """
    if role_of(lst, user):
        return True
    if user.is_authenticated and blocked_between(user, lst.owner):
        return False
    if lst.visibility in OPEN_VISIBILITIES:
        return True
    return lst.visibility == Visibility.FOLLOWERS and follows(user, lst.owner)


def can_edit(lst: List, user) -> bool:
    """Whether ``user`` may change what is on ``lst``, its order, notes and name."""
    return role_of(lst, user) in (OWNER, Role.EDITOR)


def can_manage(lst: List, user) -> bool:
    """Whether ``user`` decides who reads ``lst``, who is on it, and whether it exists."""
    return role_of(lst, user) == OWNER


def _readable_by(viewer) -> Q:
    """What a queryset of lists keeps for ``viewer`` — :func:`can_view` in SQL."""
    readable = Q(visibility__in=OPEN_VISIBILITIES)
    if not viewer.is_authenticated:
        return readable
    readable |= _given_a_place(viewer)
    actor = getattr(viewer, "fediactor", None)
    if actor is not None:
        followed = FediFollowing.objects.filter(
            actor=actor,
            remote_actor_id=OuterRef("owner__fediactor__actor_id"),
            state=FediFollowing.ACCEPTED,
        )
        readable |= Q(Exists(followed), visibility=Visibility.FOLLOWERS)
        readable &= ~out_of_sight(actor, "owner__fediactor__actor_id", muted_too=False)
    return readable | Q(owner=viewer)


def _preview_entries() -> Prefetch:
    return Prefetch(
        "entries",
        # Sliced inside the prefetch, so a list of two hundred titles is not
        # read in full to draw six posters.
        queryset=ListEntry.objects.select_related("movie", "show")[:PREVIEW_SIZE],
        to_attr="preview_entries",
    )


def _with_previews(lists: QuerySet) -> QuerySet:
    """Count each list's entries and fetch the few a row draws, in two queries."""
    return lists.annotate(entry_count=Count("entries", distinct=True)).prefetch_related(
        _preview_entries()
    )


def first_works(paths: Iterable[str]) -> dict[str, list[Movie | TvShow]]:
    """Return the first works on each list whose page is at one of ``paths``, in its order.

    What a card drawing the list's post shows: unknown paths are left out.
    """
    by_id = {}
    for path in paths:
        try:
            match = resolve(path)
        except Resolver404:
            continue
        if match.url_name == "list_detail":
            by_id[match.kwargs["list_id"]] = path
    if not by_id:
        return {}
    rows = List.objects.filter(pk__in=by_id).prefetch_related(_preview_entries())
    return {
        by_id[row.pk]: [entry.movie or entry.show for entry in row.preview_entries] for row in rows
    }


def lists_on_profile(owner, viewer) -> QuerySet:
    """The lists of ``owner`` that ``viewer`` may read, for their profile: none across a block."""
    owned = List.objects.filter(owner=owner)
    if viewer.is_authenticated and blocked_between(viewer, owner):
        return List.objects.none()
    if viewer != owner:
        owned = owned.filter(pk__in=List.objects.filter(_readable_by(viewer)).values("pk"))
    return _with_previews(owned.select_related("owner")).order_by("title", "pk")


def lists_shared_with(user) -> QuerySet:
    """Somebody else's lists ``user`` was given a place on."""
    return _with_previews(
        List.objects.filter(_given_a_place(user)).select_related("owner")
    ).order_by("title", "pk")


def lists_editable_by(user) -> QuerySet:
    """The lists ``user`` may put a work on: their own, then those they edit."""
    return (
        List.objects.filter(Q(owner=user) | (_given_a_place(user) & Q(members__role=Role.EDITOR)))
        .select_related("owner")
        .distinct()
        .order_by("title", "pk")
    )


def lists_holding(work, user) -> list[List]:
    """The lists ``user`` may edit that already hold ``work``, a film or a series."""
    field = "entries__movie" if isinstance(work, Movie) else "entries__show"
    return list(lists_editable_by(user).filter(**{field: work}))


def entries_of(lst: List) -> QuerySet:
    return lst.entries.select_related("movie", "show", "added_by")


def _what_the_reader_made_of(reader, movie_ids, show_ids) -> tuple[dict, dict]:
    """Map each title to when ``reader`` last saw it, and to the grade they gave it."""
    seen, graded = {}, {}
    if not reader.is_authenticated:
        return seen, graded
    for viewing in watched_movies(reader).filter(movie_id__in=movie_ids):
        seen[("movie", viewing.movie_id)] = viewing.watched_date
        graded[("movie", viewing.movie_id)] = viewing.rating
    wanted = set(show_ids)
    for show, when in (*watched_shows(reader), *watching_shows(reader)):
        if show.id in wanted:
            seen[("tv", show.id)] = when
    for show_id, grade in member_ratings(reader, show_ids).items():
        graded[("tv", show_id)] = grade
    return seen, graded


def list_cards(lst: List, reader) -> list[dict]:
    """Return a list's entries as shelf cards, in the order its editors chose.

    The cards a profile shelf is drawn from, so a list is narrowed and ordered by
    the same controls. Each carries its entry, its place on the list — which
    stays its place whatever the list is read by — and, for a reader who is
    somebody, their own grade and the day they last saw it.
    """
    entries = list(entries_of(lst))
    movie_ids = [entry.movie_id for entry in entries if entry.movie_id]
    show_ids = [entry.show_id for entry in entries if entry.show_id]
    seen, graded = _what_the_reader_made_of(reader, movie_ids, show_ids)
    episodes = episode_totals(show_ids)
    cards = []
    for rank, entry in enumerate(entries, start=1):
        if entry.movie_id:
            key = ("movie", entry.movie_id)
            card = movie_card(entry.movie, entry.added_at, rating=graded.get(key))
        else:
            key = ("tv", entry.show_id)
            card = show_card(
                entry.show,
                entry.added_at,
                rating=graded.get(key),
                minutes=show_length(entry.show, episodes.get(entry.show_id)),
            )
        card.update(entry=entry, rank=rank, seen=seen.get(key))
        cards.append(card)
    return cards


def list_header(lst: List) -> ListHeader:
    """Return what ``lst`` says about itself, as the post it is published in carries it.

    A description written before the cap is cut to it here, so what goes out
    always fits whatever the row holds.
    """
    return ListHeader(
        url=absolute_url(lst.get_absolute_url()),
        items_url=absolute_url(reverse("list_items", args=[lst.pk])),
        title=lst.title,
        description=normalize_newlines(lst.description).strip()[:DESCRIPTION_MAX_LENGTH],
        visibility=lst.visibility,
        created_at=lst.created_at,
        updated_at=lst.updated_at,
    )


def listed_works(lst: List, *, start: int = 0, stop: int | None = None) -> list[ListedWork]:
    """Return the titles of ``lst`` from ``start`` to ``stop``, in the order its editors chose.

    Each is named by the address its catalogue document is served at, which the
    ids alone spell: nothing is joined.
    """
    rows = lst.entries.order_by("position", "pk").values_list("movie_id", "show_id", "note")
    return [
        ListedWork(
            url=absolute_url(
                reverse("movie_details", args=[movie_id])
                if movie_id
                else reverse("tv_show", args=[show_id])
            ),
            note=normalize_newlines(note).strip(),
        )
        for movie_id, show_id, note in rows[start:stop]
    ]


def lists_due(*, now: datetime, quiet: timedelta, limit: int | None = None) -> list[int]:
    """Return the ids of the lists whose post is behind them and that have been still for ``quiet``.

    Oldest change first, so a sweep cut at ``limit`` leaves the newest for the next one.
    Only an active owner with an identity publishes; the others are left until they can.
    """
    due = (
        List.objects.filter(
            owner__is_active=True,
            owner__fediactor__isnull=False,
            updated_at__lte=now - quiet,
        )
        .filter(Q(note_updated_at__isnull=True) | Q(updated_at__gt=F("note_updated_at")))
        .order_by("updated_at", "pk")
        .values_list("pk", flat=True)
    )
    return list(due[:limit])
