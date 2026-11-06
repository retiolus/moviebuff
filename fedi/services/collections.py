"""Walk an ActivityStreams collection without trusting what it returns.

A remote collection is hostile input: it can page for ever, grow without bound,
point somewhere else halfway through, or answer with something that is not JSON
at all. Every walk is therefore capped in pages and items, refuses a page that
leaves the actor's own host, reads a bounded number of bytes, and is dialled at
an address judged to be on the public internet — the host being the one that
vouched for the collection says nothing about where that host now resolves.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from urllib.parse import urlparse

import requests
from django.conf import settings

from fedi.audience import as_fetched
from fedi.models import FediActor
from fedi.utils import AP_ACCEPT, checked_addresses, read_capped, signed_get
from moviebuff.logs import log_evt

AS2_PROFILE = "https://www.w3.org/ns/activitystreams"

DEFAULT_MAX_PAGES = 3
DEFAULT_MAX_ITEMS = 60
MAX_BODY_BYTES = 1024 * 1024
TIMEOUT_S = 10.0
BODY_SECONDS = 30.0


def _same_host(reference_uri: str, url: str) -> bool:
    """Return whether ``url`` stays on the host that vouched for the collection."""
    if not reference_uri:
        return True
    return (urlparse(reference_uri).hostname or "").lower() == (
        urlparse(url).hostname or ""
    ).lower()


def _is_activitypub(response) -> bool:
    """Return whether the response really is ActivityStreams, per ActivityPub §3.2."""
    parts = [p.strip() for p in response.headers.get("Content-Type", "").split(";")]
    if not parts:
        return False
    if parts[0] == "application/activity+json":
        return True
    if parts[0] != "application/ld+json":
        return False
    return any(p.startswith("profile=") and AS2_PROFILE in p for p in parts[1:])


def fetch_page(
    url: str,
    *,
    reference_uri: str = "",
    signer: FediActor | None = None,
    signed: bool = True,
    admit: Callable[[], bool] | None = None,
) -> dict | None:
    """Fetch one collection page, or ``None`` when it cannot be trusted.

    Asked as ``signer`` when given — a member the collection is for — and as the
    server otherwise; unsigned when ``signed`` is off, for a server that refuses
    a signature it cannot check instead of reading the request as anyone's.
    ``admit`` is asked before the request is made, and a refusal makes none.
    """
    if not url or not url.startswith("https://"):
        return None
    if not _same_host(reference_uri, url):
        log_evt("collection.fetch.foreign_host", url=url, reference=reference_uri)
        return None
    # The host was vouched for by the document that named it; where that host
    # lives is another question, and one nobody was asking here. A collection
    # answering with a `next` that resolves inside this network is the plainest
    # way there is to make this server fetch its own neighbours.
    addresses = checked_addresses(url)
    if not addresses:
        log_evt("collection.fetch.refused", url=url)
        return None
    if admit is not None and not admit():
        log_evt("collection.fetch.throttled", url=url)
        return None

    headers = {
        "Accept": AP_ACCEPT,
        "User-Agent": settings.ACTIVITYPUB_USER_AGENT,
    }
    try:
        response = signed_get(
            url,
            headers=headers,
            timeout=TIMEOUT_S,
            addresses=addresses,
            signer=signer,
            signed=signed,
            stream=True,
            within=TIMEOUT_S + BODY_SECONDS,
        )
        # Streamed, so that the cap is applied as the body is read rather than
        # after all of it, inflated, is held; and given back whichever way this
        # block is left.
        try:
            if response.status_code != 200 or not _is_activitypub(response):
                log_evt(
                    "collection.fetch.rejected",
                    url=url,
                    status=response.status_code,
                    content_type=response.headers.get("Content-Type", ""),
                )
                return None
            body = read_capped(response, MAX_BODY_BYTES, seconds=BODY_SECONDS)
        finally:
            response.close()
    except (requests.RequestException, OSError) as exc:
        log_evt("collection.fetch.error", url=url, error=str(exc))
        return None

    if len(body) > MAX_BODY_BYTES:
        log_evt("collection.fetch.too_large", url=url)
        return None
    try:
        page = json.loads(body)
    except (ValueError, RecursionError):
        log_evt("collection.fetch.invalid_json", url=url)
        return None
    if not isinstance(page, dict):
        return None
    for field in ("orderedItems", "items"):
        if isinstance(page.get(field), list):
            page[field] = [as_fetched(item, response.signed_by) for item in page[field]]
    return page


def _page_items(page: dict) -> list:
    """Return a page's entries, ordered or not (ActivityStreams 2.0 §5.2)."""
    items = page.get("orderedItems")
    if items is None:
        items = page.get("items")
    if isinstance(items, dict):
        return [items]
    return items if isinstance(items, list) else []


def _named_only(page: dict) -> str:
    """Return the address an embedded collection names when it carries nothing.

    A collection may be given by value or by reference (ActivityStreams 2.0
    §5), and an object hangs its own collections off itself by reference: a
    note's ``replies`` is an id and a type and nothing else — which is what this
    server emits, and what Mastodon emits. Taken for a page it is an empty one,
    so a conversation read that way came back empty with its address sitting
    right there in the object.

    A collection that really is empty says so with an ``items`` of its own, and
    is left alone: the difference between carrying nothing and saying nothing is
    the presence of the key, not the length of the list.
    """
    if "items" in page or "orderedItems" in page or page.get("first"):
        return ""
    address = page.get("id")
    return address if isinstance(address, str) and address else ""


def _first_page(
    collection_or_uri,
    *,
    reference_uri: str,
    start_url: str,
    signer=None,
    signed: bool = True,
    admit=None,
):
    """Return the page a walk begins at, resuming mid-collection when asked."""
    asked = {"reference_uri": reference_uri, "signer": signer, "signed": signed, "admit": admit}
    if start_url:
        return fetch_page(start_url, **asked)
    page = (
        collection_or_uri
        if isinstance(collection_or_uri, dict)
        else fetch_page(collection_or_uri, **asked)
    )
    if not isinstance(page, dict):
        return None
    # Once, and under the same host and content-type checks as any other page.
    named = _named_only(page)
    if named:
        page = fetch_page(named, **asked)
        if not isinstance(page, dict):
            return None
    first = page.get("first")
    if not first:
        return page
    if isinstance(first, dict):
        return first
    return fetch_page(first, **asked)


def collection_pages(
    collection_or_uri,
    *,
    reference_uri: str = "",
    max_pages: int = DEFAULT_MAX_PAGES,
    start_url: str = "",
    signer: FediActor | None = None,
    signed: bool = True,
    admit: Callable[[], bool] | None = None,
):
    """Yield ``(items, next_url)`` for each page of a collection, in order.

    ``next_url`` is where the walk would carry on, and is ``""`` once there is
    nowhere left to go. Handing it back is what lets a caller stop at its budget
    and take the walk up later from there, instead of reading the same first
    pages over and over and never reaching the rest — see
    :func:`fedi.services.remote_sync.sync_remote_actor`. Pass it as ``start_url``
    to resume; the page is fetched under the same host and content-type checks
    as any other, because a stored cursor is still another server's URL.
    """
    page = _first_page(
        collection_or_uri,
        reference_uri=reference_uri,
        start_url=start_url,
        signer=signer,
        signed=signed,
        admit=admit,
    )
    seen_pages: set[str] = {start_url} if start_url else set()
    walked = 0
    while isinstance(page, dict) and walked < max_pages:
        following = page.get("next")
        if isinstance(following, dict):
            following = following.get("id")
        # A collection that points back at a page we already read would loop.
        if not isinstance(following, str) or following in seen_pages:
            following = ""
        yield _page_items(page), following
        walked += 1
        # Checked before the fetch, not after: a walk that has spent its budget
        # hands back where it got to, and reading one more page to throw it away
        # is a request to another server for nothing.
        if not following or walked >= max_pages:
            return
        seen_pages.add(following)
        page = fetch_page(
            following, reference_uri=reference_uri, signer=signer, signed=signed, admit=admit
        )


def collection_items(
    collection_or_uri,
    *,
    reference_uri: str = "",
    max_pages: int = DEFAULT_MAX_PAGES,
    max_items: int = DEFAULT_MAX_ITEMS,
    signer: FediActor | None = None,
    signed: bool = True,
    admit: Callable[[], bool] | None = None,
) -> list:
    """Return up to ``max_items`` entries from a collection, newest page first.

    Accepts either an embedded collection or its IRI, follows ``first`` and then
    ``next``, and stops at the first page it cannot trust.
    """
    items: list = []
    for entries, _following in collection_pages(
        collection_or_uri,
        reference_uri=reference_uri,
        max_pages=max_pages,
        signer=signer,
        signed=signed,
        admit=admit,
    ):
        items.extend(entries)
        if len(items) >= max_items:
            break
    return items[:max_items]
