"""Who may read and change a list, and the lists a page shows.

Every rule about access lives here, so the list page, the profile tab and the
picker on a film cannot disagree about what somebody is allowed to see.
"""

from django.db.models import Count, Exists, OuterRef, Prefetch, Q, QuerySet

from fedi.models import FediFollowing
from moviebuff.shelves import movie_card, show_card, show_length
from movies.models import Movie
from movies.selectors import watched_movies
from tv.selectors import episode_totals, member_ratings, watched_shows, watching_shows

from .models import OPEN_VISIBILITIES, List, ListEntry, ListMember, Role, Visibility

OWNER = "owner"

# How many posters a row of lists draws.
PREVIEW_SIZE = 6


def _member(lst: List, user) -> ListMember | None:
    if not user.is_authenticated:
        return None
    return next((m for m in lst.members.all() if m.user_id == user.pk), None)


def follows(user, owner) -> bool:
    """Whether ``user`` follows ``owner`` and was accepted."""
    actor = getattr(user, "fediactor", None) if user.is_authenticated else None
    owner_actor = getattr(owner, "fediactor", None)
    if actor is None or owner_actor is None:
        return False
    return FediFollowing.objects.filter(
        actor=actor, remote_actor_id=owner_actor.actor_id, state=FediFollowing.ACCEPTED
    ).exists()


def role_of(lst: List, user) -> str | None:
    """Return ``"owner"``, ``"editor"``, ``"viewer"`` or ``None`` for ``user`` on ``lst``."""
    if not user.is_authenticated:
        return None
    if lst.owner_id == user.pk:
        return OWNER
    member = _member(lst, user)
    return member.role if member else None


def can_view(lst: List, user) -> bool:
    """Whether ``user`` may read ``lst``.

    Anyone reads an open list. A list for followers is read by the accounts that
    follow its owner, and a private one by nobody but its owner — and, for both,
    by whoever the owner shared it with, whatever they follow.
    """
    if lst.visibility in OPEN_VISIBILITIES or role_of(lst, user):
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
    readable |= Q(owner=viewer) | Q(members__user=viewer)
    actor = getattr(viewer, "fediactor", None)
    if actor is not None:
        followed = FediFollowing.objects.filter(
            actor=actor,
            remote_actor_id=OuterRef("owner__fediactor__actor_id"),
            state=FediFollowing.ACCEPTED,
        )
        readable |= Q(Exists(followed), visibility=Visibility.FOLLOWERS)
    return readable


def _with_previews(lists: QuerySet) -> QuerySet:
    """Count each list's entries and fetch the few a row draws, in two queries."""
    return lists.annotate(entry_count=Count("entries", distinct=True)).prefetch_related(
        Prefetch(
            "entries",
            # Sliced inside the prefetch, so a list of two hundred titles is not
            # read in full to draw six posters.
            queryset=ListEntry.objects.select_related("movie", "show")[:PREVIEW_SIZE],
            to_attr="preview_entries",
        )
    )


def lists_on_profile(owner, viewer) -> QuerySet:
    """The lists of ``owner`` that ``viewer`` may read, for their profile."""
    owned = List.objects.filter(owner=owner)
    if viewer != owner:
        owned = owned.filter(pk__in=List.objects.filter(_readable_by(viewer)).values("pk"))
    return _with_previews(owned.select_related("owner")).order_by("title", "pk")


def lists_shared_with(user) -> QuerySet:
    """Somebody else's lists ``user`` was given a place on."""
    return _with_previews(List.objects.filter(members__user=user).select_related("owner")).order_by(
        "title", "pk"
    )


def lists_editable_by(user) -> QuerySet:
    """The lists ``user`` may put a work on: their own, then those they edit."""
    return (
        List.objects.filter(Q(owner=user) | Q(members__user=user, members__role=Role.EDITOR))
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
