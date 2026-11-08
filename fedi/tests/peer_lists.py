"""Posts carrying a peer's list, in the shape NeoDB and MovieBuff servers send them."""

import json

from fedi.audience import AS_PUBLIC
from fedi.services.pieces import SHELF_ITEM_TYPE, SHELF_TYPE
from fedi.tests.fakes import ServedBody

BOB = "https://remote.example/users/bob"
CAROL = "https://remote.example/users/carol"
LIST_ID = "https://remote.example/lists/7/"
ITEMS_URL = "https://remote.example/lists/7/items?page=1"
AS2 = "application/activity+json"

EARLY = "2026-10-01T10:00:00.000000+00:00"
LATER = "2026-10-02T10:00:00.000000+00:00"
LATEST = "2026-10-03T10:00:00.000000+00:00"


def work(index: int) -> str:
    return f"https://remote.example/movies/{index}"


def item(url: str, note: str = "") -> dict:
    entry = {"type": SHELF_ITEM_TYPE, "withRegardTo": url}
    if note:
        entry["commentText"] = note
    return entry


def list_post(
    index: int = 1,
    *,
    verb: str = "Create",
    author: str = BOB,
    list_id: str = LIST_ID,
    name: str = "Films for a rainy Sunday",
    published: str = EARLY,
    updated: str | None = EARLY,
    items: list | None = None,
    first: str | None = None,
    to: list | None = None,
    cc: list | None = None,
    **envelope,
) -> dict:
    """Return a ``verb`` of the ``index``-th post carrying a list, inline unless ``first``.

    ``items`` left out with no ``first`` says nothing of the titles; extra
    keywords replace or add envelope fields (``None`` removes one).
    """
    shelf = {
        "id": list_id,
        "type": SHELF_TYPE,
        "name": name,
        "content": "Slow ones.",
        "mediaType": "text/plain",
        "published": published,
        "updated": updated,
        "attributedTo": author,
        "href": list_id,
        "totalItems": len(items or []),
    }
    if updated is None:
        del shelf["updated"]
    if first is not None:
        shelf["first"] = first
    if items is not None:
        shelf["orderedItems"] = items
    for field, value in envelope.items():
        if value is None:
            shelf.pop(field, None)
        else:
            shelf[field] = value
    stamp = "".join(c for c in str(updated) if c.isalnum())
    addressing = {
        "to": to if to is not None else [AS_PUBLIC],
        "cc": cc if cc is not None else [f"{author}/followers"],
    }
    return {
        "id": f"https://remote.example/activities/list-{index}-{verb.lower()}-{stamp}",
        "type": verb,
        "actor": author,
        **addressing,
        "object": {
            "id": f"https://remote.example/notes/list-{index}/",
            "type": "Note",
            "attributedTo": author,
            "content": f"<p>{name}</p>",
            "published": published,
            **addressing,
            "relatedWith": [shelf],
        },
    }


def note_url(index: int = 1) -> str:
    """Return the address a ``list_post`` of ``index`` is kept under."""
    return f"https://remote.example/notes/list-{index}"


class Answer:
    """What a peer's server answers a GET with, the way ``signed_get`` hands it back."""

    def __init__(self, payload=None, *, status: int = 200, content_type: str = AS2, body=None):
        self.status_code = status
        self.headers = {"Content-Type": content_type}
        self.signed_by = None
        self.raw = ServedBody(body if body is not None else json.dumps(payload).encode())

    def close(self):
        pass


def page(items: list, *, following: str = "") -> dict:
    """Return one page of a list's titles."""
    answer = {"type": "OrderedCollectionPage", "orderedItems": items}
    if following:
        answer["next"] = following
    return answer
