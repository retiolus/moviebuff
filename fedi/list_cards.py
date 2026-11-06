"""How a list a post carries is drawn here: the card in a feed, and what it shows of the list.

A post carrying a list is drawn as the list — its name, how many titles it
holds, the first few posters — and never from a link its author supplied: what
is drawn is what this server can vouch for. One of ours is drawn from the
envelope its post carries, which this server wrote, and its posters from the
list itself, which most envelopes name by reference only
(:data:`works_on_our_lists`), for the whole page at once.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass

from django.dispatch import Signal

from movies.models import Movie
from tv.models import TvShow

from .cards import list_count, our_list_href
from .services.pieces import list_envelope_in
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
    count: int  # titles on it
    posters: tuple[dict, ...]  # up to PREVIEW_POSTERS {"url", "title", "href"}
    reading: bool = False  # a peer's list whose titles are still being read


def list_previews(notes: Iterable[dict]) -> dict[str, ListPreview]:
    """Return what each card shows of the list its note carries, keyed by the note's id.

    Notes carrying no list cost nothing: a page without lists asks no query.
    """
    envelopes = {}
    for obj in notes:
        envelope = list_envelope_in(obj)
        note_id = normalize_ap_id(obj.get("id") or "")
        if envelope and is_local_iri(note_id):
            envelopes[note_id] = envelope
    return _our_previews(envelopes) if envelopes else {}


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
            count=list_count(envelope),
            posters=tuple(map(_poster, works.get(paths[note_id], ())[:PREVIEW_POSTERS])),
        )
        for note_id, envelope in envelopes.items()
    }
