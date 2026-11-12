"""How a list a post carries is drawn here: the card in a feed, a peer's lists on their page,
one of them read like a shelf.

A post carrying a list is drawn as the list — its name, how many titles it
holds, the first few posters — and never from a link its author supplied: what
is drawn is what this server can vouch for. One of ours is drawn from the
envelope its post carries, which this server wrote, and its posters from the
list itself, which most envelopes name by reference only
(:data:`works_on_our_lists`), for the whole page at once. A peer's is drawn from
what this server kept of it (:class:`fedi.models.FediRemoteList`), and only once
it holds the list.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass

from django.contrib.auth.base_user import AbstractBaseUser
from django.contrib.auth.models import AnonymousUser
from django.db.models import Count, Prefetch, Q, QuerySet
from django.dispatch import Signal

from moviebuff.shelves import movie_card, show_card, show_length, what_the_reader_made_of
from movies.models import Movie
from tv.models import TvShow
from tv.selectors import episode_totals

from .cards import list_count, our_list_href
from .models import (
    FediRemoteActivity,
    FediRemoteActor,
    FediRemoteList,
    FediRemoteListItem,
    ListItemUnmatched,
)
from .selectors import newest_per_note, readable_posts
from .services.pieces import list_envelope_in, list_name
from .services.remote_lists import walk_given_up, walk_owed
from .spoilers import folded_marks
from .swr import schedule_list_checks
from .utils import normalize_ap_id
from .utils_remote import is_local_iri

# As many as a list's row on a profile shows.
PREVIEW_POSTERS = 6

# Asked of the app that keeps this server's lists, which this one cannot know:
# sent with ``paths``, the pages here of the lists a page draws, and answered
# with the first works on each, ``{path: [Movie | TvShow, ...]}``, in their order.
works_on_our_lists = Signal()


@dataclass(frozen=True)
class ListPreview:
    """What a card shows of the list a post carries."""

    href: str  # the list's page here
    name: str
    count: int  # titles on it
    posters: tuple[dict, ...]  # up to PREVIEW_POSTERS {"url", "title", "href"}
    reading: bool = False  # a peer's list whose titles are still being read
    left_out: int = 0  # a peer's items that are neither a film nor a whole series
    unreadable: int = 0  # a peer's titles that could not be read
    host: str = ""  # the peer's server, where those stay


def list_previews(
    posts: Iterable[tuple[str, dict]], *, reaches_out: bool
) -> dict[tuple[str, str], ListPreview]:
    """Return what each card shows of the list its post carries, by ``(author, note id)``.

    ``posts`` pairs each note with the peer who sent it, or with ``""`` for one
    of ours. Whose a post is comes from the row that holds it and never from the
    note, which says whatever its sender wrote: a peer's post is drawn as the
    list this server holds under the same author and address, and as no other.

    Notes carrying no list cost nothing: a page without lists asks no query, and
    one with lists a fixed number, whatever its size. A peer's list whose author
    nobody here follows is asked after by a worker as it is drawn
    (:func:`fedi.swr.schedule_list_checks`), when ``reaches_out``.
    """
    ours, theirs = {}, set()
    for author, obj in posts:
        envelope = list_envelope_in(obj)
        if not envelope:
            continue
        note_id = normalize_ap_id(obj.get("id") or "")
        if author:
            theirs.add((author, note_id))
        elif is_local_iri(note_id):
            ours[note_id] = envelope
    previews = {("", note_id): seen for note_id, seen in _our_previews(ours).items()}
    if theirs:
        held = FediRemoteList.objects.filter(
            remote_actor_id__in={author for author, _ in theirs},
            note_id__in={note_id for _, note_id in theirs},
        )
        drawn = [
            row for row in _with_previews(held) if (row.remote_actor_id, row.note_id) in theirs
        ]
        if reaches_out:
            schedule_list_checks(drawn)
        for row in drawn:
            reading, unreadable = how_far_read(row)
            previews[row.remote_actor_id, row.note_id] = ListPreview(
                href=row.get_absolute_url(),
                name=str(row),
                count=row.shown,
                posters=tuple(map(_poster, preview_works(row))),
                reading=reading,
                left_out=row.left_out,
                unreadable=unreadable,
                host=row.remote_actor.host,
            )
    return previews


def _poster(work: Movie | TvShow) -> dict:
    return {
        "url": work.poster_url_card,
        "title": work.display_title,
        "href": work.get_absolute_url(),
    }


def _our_previews(envelopes: dict[str, dict]) -> dict[str, ListPreview]:
    """Draw our own lists from the envelopes their posts carry, which this server wrote.

    The posters are the first works on the list as it stands: an envelope names
    the titles inline only for a list kept for followers.
    """
    paths = {note_id: our_list_href(envelope) for note_id, envelope in envelopes.items()}
    works = {}
    if any(paths.values()):
        asked = {path for path in paths.values() if path}
        for _receiver, found in works_on_our_lists.send(sender=None, paths=asked):
            works.update(found)
    return {
        note_id: ListPreview(
            href=paths[note_id],
            name=list_name(envelope),
            count=list_count(envelope),
            posters=tuple(map(_poster, works.get(paths[note_id], ())[:PREVIEW_POSTERS])),
        )
        for note_id, envelope in envelopes.items()
    }


# The items that name a work here; the others are pending, left out or unreadable.
_SHOWN = Q(movie__isnull=False) | Q(show__isnull=False)


def _with_previews(lists: QuerySet[FediRemoteList]) -> QuerySet[FediRemoteList]:
    """Count the works each list names and fetch the few a row draws, in two queries.

    Counted as works rather than items: two spellings of one work, or two films
    since merged, are one title on the list's page.
    """
    named = FediRemoteListItem.objects.filter(_SHOWN).select_related("movie", "show")
    return (
        lists.select_related("remote_actor")
        .annotate(
            shown=Count("items__movie", distinct=True) + Count("items__show", distinct=True),
            pending=Count(
                "items",
                filter=Q(items__movie__isnull=True, items__show__isnull=True, items__unmatched=""),
            ),
            left_out=Count("items", filter=Q(items__unmatched=ListItemUnmatched.OTHER)),
            unreadable_items=Count(
                "items", filter=Q(items__unmatched=ListItemUnmatched.UNREADABLE)
            ),
            kept=Count("items"),
        )
        .prefetch_related(
            Prefetch(
                "items",
                # Sliced inside the prefetch, so a list of a thousand titles is not
                # read in full to draw six posters.
                queryset=named[:PREVIEW_POSTERS],
                to_attr="preview_items",
            )
        )
    )


def how_far_read(row: FediRemoteList) -> tuple[bool, int]:
    """Say whether a row of :func:`peer_lists` is still being read, and how many titles were not.

    The account its page gives (:func:`what_was_read`), from the counts read with the row.
    """
    reading, unreadable, _capped = _shortfall(
        row, kept=row.kept, unreadable=row.unreadable_items, pending=row.pending
    )
    return reading, unreadable


def _shortfall(
    row: FediRemoteList, *, kept: int, unreadable: int, pending: int
) -> tuple[bool, int, bool]:
    """Say whether ``row`` is being read, how many titles were not, and if a cap cut it short."""
    reading = walk_owed(row) or pending > 0
    unread = 0 if reading else max(row.total - kept, 0)
    # Short only because a cap stopped the read; whatever else falls short of the
    # total could not be read.
    capped = bool(unread and kept and row.items_capped and not walk_given_up(row))
    return reading, unreadable + (0 if capped else unread), capped


def _work_of(item: FediRemoteListItem) -> tuple[tuple[str, int], Movie | TvShow]:
    """Key an item's work the way a shelf card's kind spells it."""
    if item.movie_id:
        return ("movie", item.movie_id), item.movie
    return ("tv", item.show_id), item.show


def _once_each(items: Iterable[FediRemoteListItem]) -> list[FediRemoteListItem]:
    """Keep the first item naming each work: an item naming one already shown is skipped."""
    seen, kept = set(), []
    for item in items:
        key, _work = _work_of(item)
        if key not in seen:
            seen.add(key)
            kept.append(item)
    return kept


def preview_works(row: FediRemoteList) -> list[Movie | TvShow]:
    """Return the works a row of a peer's list draws, as fetched by :func:`peer_lists`."""
    return [_work_of(item)[1] for item in _once_each(row.preview_items)]


def readable_peer_lists(
    remote_actor: FediRemoteActor | str, reader: AbstractBaseUser | AnonymousUser | None
) -> QuerySet[FediRemoteList]:
    """The lists of a peer ``reader`` may read, bare enough to be counted cheaply.

    Read by the rule their posts are read by (:func:`fedi.selectors.readable_posts`).
    """
    return readable_posts(FediRemoteList.objects.filter(remote_actor=remote_actor), reader)


def may_read_list(row: FediRemoteList, reader: AbstractBaseUser | AnonymousUser | None) -> bool:
    """Say whether ``reader`` may read ``row``, by the rule of :func:`readable_peer_lists`."""
    return readable_peer_lists(row.remote_actor_id, reader).filter(pk=row.pk).exists()


def carrier_post(
    row: FediRemoteList, reader: AbstractBaseUser | AnonymousUser | None
) -> int | None:
    """Return the post carrying ``row``, as the post's id here, if ``reader`` may read it.

    Where its replies and reactions are, and its menu with Report: every server
    names the post when it reports a list, never the list.
    """
    return (
        readable_posts(
            newest_per_note(
                FediRemoteActivity.objects.filter(
                    remote_actor_id=row.remote_actor_id,
                    object_id=row.note_id,
                    type__in=["Create", "Update"],
                )
            ),
            reader,
        )
        .values_list("pk", flat=True)
        .first()
    )


def peer_lists(
    remote_actor: FediRemoteActor, reader: AbstractBaseUser | AnonymousUser | None
) -> QuerySet[FediRemoteList]:
    """The lists of a peer ``reader`` may read, as the Lists tab of their page draws them."""
    return _with_previews(readable_peer_lists(remote_actor, reader)).order_by("name", "pk")


def remote_list_cards(
    row: FediRemoteList, reader: AbstractBaseUser | AnonymousUser | None
) -> list[dict]:
    """Return the titles a peer's list names here as shelf cards, in the peer's order.

    Ranked over the titles shown, as NeoDB numbers a collection over the works it
    could resolve, so a list read whole counts 1 to n whatever was left out.
    Each card carries the peer's note, folded where its author folded it, and
    for a reader who is somebody their own grade and the day they last saw it.
    """
    items = _once_each(
        FediRemoteListItem.objects.filter(_SHOWN, list=row).select_related("movie", "show")
    )
    movie_ids = [item.movie_id for item in items if item.movie_id]
    show_ids = [item.show_id for item in items if item.show_id]
    seen, graded = what_the_reader_made_of(reader, movie_ids, show_ids)
    episodes = episode_totals(show_ids)
    cards = []
    for rank, item in enumerate(items, start=1):
        key, work = _work_of(item)
        if item.movie_id:
            card = movie_card(work, None, rating=graded.get(key))
        else:
            card = show_card(
                work,
                None,
                rating=graded.get(key),
                minutes=show_length(work, episodes.get(item.show_id)),
            )
        card.update(rank=rank, seen=seen.get(key), note=folded_marks(item.note))
        cards.append(card)
    return cards


def what_was_read(row: FediRemoteList) -> dict:
    """Say how much of a peer's list this server read, and what it left out, in one query.

    The page is drawn from what was kept, and a list read in part would otherwise
    pass for the whole of it.
    """
    counts = FediRemoteListItem.objects.filter(list=row).aggregate(
        kept=Count("pk"),
        left_out=Count("pk", filter=Q(unmatched=ListItemUnmatched.OTHER)),
        unreadable=Count("pk", filter=Q(unmatched=ListItemUnmatched.UNREADABLE)),
        pending=Count("pk", filter=Q(movie__isnull=True, show__isnull=True, unmatched="")),
    )
    reading, unreadable, capped = _shortfall(
        row, kept=counts["kept"], unreadable=counts["unreadable"], pending=counts["pending"]
    )
    return {
        **counts,
        "total": row.total,
        "reading": reading,
        "unreadable": unreadable,
        "capped": capped,
    }
