"""What a NeoDB server checks before it keeps a copy of a list, re-implemented.

Only the checks that decide whether a post of ours is mirrored, and with which
visibility: each is read from NeoDB's source at 32a95af (Takahē vendored), and
each line names where. What NeoDB does once it accepts — resolving titles,
fetching pages — is not modelled.
"""

from urllib.parse import urlparse

from django.utils import timezone
from django.utils.dateparse import parse_datetime

from fedi.audience import AS_PUBLIC
from fedi.utils import wire_body

# takahe/takahe/settings.py JSONLD_MAX_SIZE, checked on the raw body in
# takahe/users/views/activitypub.py before anything is parsed.
INBOX_MAX_BYTES = 1024 * 50

# Takahē's Post.Visibilities (takahe/activities/models/post.py).
TAKAHE_PUBLIC, TAKAHE_UNLISTED, TAKAHE_FOLLOWERS, TAKAHE_MENTIONED = 0, 1, 2, 3

# neodb/takahe/ap_handlers.py _supported_ap_journal_types.
JOURNAL_TYPES = frozenset({"Status", "Rating", "Comment", "Review", "Note", "Shelf"})


def mirrored(visibility: int) -> str:
    """Return what :func:`neodb_would_mirror` says of a list NeoDB keeps at ``visibility``."""
    return f"mirrored, visibility {visibility}"


def _host(url) -> str | None:
    return urlparse(url).hostname if isinstance(url, str) else None


def _listed(value) -> list:
    if not value:
        return []
    return value if isinstance(value, list) else [value]


def _compacted(address: str) -> str:
    # Takahē reads the post after a JSON-LD round trip with the sender's context
    # (canonicalise, takahe/core/ld.py), which writes the public collection as
    # the compact IRI "as:Public".
    return "as:Public" if address == AS_PUBLIC else address


def _takahe_visibility(note: dict, followers_url: str) -> int:
    # Post.by_ap: ``to`` and ``cc`` are lowercased, then the followers URI is
    # looked for in ``to`` as the author's actor document spells it.
    to = [_compacted(x).lower() for x in _listed(note.get("to"))]
    cc = [_compacted(x).lower() for x in _listed(note.get("cc"))]
    if "public" in to or "as:public" in to:
        return TAKAHE_PUBLIC
    if "public" in cc or "as:public" in cc:
        return TAKAHE_UNLISTED
    if followers_url in to:
        return TAKAHE_FOLLOWERS
    return TAKAHE_MENTIONED


def _neodb_visibility(takahe: int) -> int:
    # neodb/takahe/utils.py Takahe.visibility_t2n.
    return {TAKAHE_FOLLOWERS: 1, TAKAHE_MENTIONED: 2}.get(takahe, 0)


def neodb_would_mirror(activity: dict, author) -> str:
    """Return :func:`mirrored` with NeoDB's visibility, or the first reason it refuses.

    ``author`` is the ``FediActor`` the activity is sent as.
    """
    if len(wire_body(activity)) > INBOX_MAX_BYTES:
        return "inbox body over 50 KiB"
    # Post.handle_create_ap / handle_update_ap.
    if activity.get("type") not in ("Create", "Update"):
        return "neither a Create nor an Update"
    note = activity.get("object")
    if not isinstance(note, dict):
        return "no object"
    # Post.by_ap: the primary fields are strings, the note's host is its author's,
    # and only the stored author may change a post.
    if not all(isinstance(note.get(key), str) for key in ("id", "attributedTo", "type")):
        return "id, attributedTo or type is not a string"
    if _host(note["id"]) != _host(note["attributedTo"]):
        return "the note's id is not on its author's host"
    if note["attributedTo"] != author.actor_id:
        return "attributed to somebody else"
    visibility = _takahe_visibility(note, author.followers_url)
    # Post.by_ap: only a note with relatedWith is kept as type_data for NeoDB.
    if "relatedWith" not in note:
        return "no relatedWith"
    # _parse_items and _parse_piece_objects (neodb/takahe/ap_handlers.py) index
    # obj["type"] unguarded: an entry without one raises.
    for field in ("tag", "relatedWith"):
        for entry in _listed(note.get(field)):
            if not isinstance(entry, dict) or "type" not in entry:
                return f"an entry of {field} without a type"
    pieces = [p for p in _listed(note["relatedWith"]) if p["type"] in JOURNAL_TYPES]
    shelves = [p for p in pieces if p["type"] == "Shelf"]
    if not shelves:
        return "no Shelf among the pieces"
    shelf = shelves[0]
    # _ShelfDispatcher: a shelfType routes to an account's own shelves.
    if shelf.get("shelfType"):
        return "a shelf, not a collection"
    # List.update_by_ap_envelope (neodb/journal/models/itemlist.py); is_valid_url
    # also resolves the host, which a test may not do.
    list_id = shelf.get("id")
    if not isinstance(list_id, str) or urlparse(list_id).scheme not in ("http", "https"):
        return "the envelope's id is not a URL"
    if _host(list_id) != _host(author.actor_id):
        return "the envelope's id is not on its author's host"
    edited = parse_datetime(shelf.get("updated") or shelf.get("published") or "")
    published = parse_datetime(shelf.get("published") or "")
    if not edited or not published or timezone.is_naive(edited) or timezone.is_naive(published):
        return "a date missing or without its offset"
    # extract_items_url (neodb/journal/jobs/list_sync.py) and the inline orderedItems.
    pages = shelf.get("first") or shelf.get("items")
    by_reference = isinstance(pages, str) or (
        isinstance(pages, dict) and isinstance(pages.get("id"), str)
    )
    inline = shelf.get("orderedItems")
    if not by_reference and not isinstance(inline, list):
        return "no titles inline and no address for them"
    # Collection._sync_members_from_ap keeps ShelfItems with a string withRegardTo.
    for entry in inline if isinstance(inline, list) else []:
        if not (
            isinstance(entry, dict)
            and entry.get("type") == "ShelfItem"
            and isinstance(entry.get("withRegardTo"), str)
        ):
            return "a title NeoDB would drop"
    return mirrored(_neodb_visibility(visibility))
