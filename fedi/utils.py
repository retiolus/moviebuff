import base64
import binascii
import hashlib
import ipaddress
import json
import logging
import re
import socket
import time
import uuid
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from email.utils import formatdate, parsedate_to_datetime
from urllib.parse import urlencode, urljoin, urlparse, urlunparse

import bleach
import requests
import urllib3
from cryptography.exceptions import InvalidSignature, UnsupportedAlgorithm
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from cryptography.hazmat.primitives.serialization import (
    load_pem_private_key,
    load_pem_public_key,
)
from django.conf import settings
from django.core.cache import cache
from django.core.exceptions import ImproperlyConfigured
from django.db import IntegrityError, transaction
from django.http import HttpRequest
from django.urls import reverse
from django.utils.dateparse import parse_datetime
from django.utils.http import parse_header_parameters

from moviebuff import dialling
from moviebuff.logs import log_evt
from movies.models import Movie

from .audience import AS_PUBLIC, Visibility, as_fetched
from .models import (
    FediActivity,
    FediActor,
    FediDelivery,
    FediDomainBlock,
    FediFollower,
    FediInstanceActor,
    FediReach,
    FediRemoteKey,
    domain_block_of,
    server_of,
)
from .services.host_budget import HOST_BUDGET, HostBudget, authority_of, budget_for
from .utils_remote import (
    PEER_MARKUP_MOST_DRAWN,
    holds_too_much_in_tags,
    markup_within_reach,
    peer_link,
)

logger = logging.getLogger(__name__)

AS_NAMESPACE = "https://www.w3.org/ns/activitystreams"
AP_MEDIA_TYPE = f'application/ld+json; profile="{AS_NAMESPACE}"'

# What this server asks for when it fetches a document from a peer: both
# spellings ActivityPub §3.2 makes equivalent, and **no parameters on either**.
#
# The profile parameter belongs on what a server sends, not on what it asks
# for. NeoDB matches the header it receives against a handful of exact strings,
# so ``application/activity+json`` is answered with a catalogue entry while the
# same thing carrying ``profile=`` — or a ``q=`` — is answered with a web page,
# and a film asked for the polite way came back as 28 kB of HTML that parses as
# nothing at all. Measured against neodb.social; a server that reads the header
# properly is unaffected by which of the two it finds.
AP_ACCEPT = "application/activity+json, application/ld+json"

# The namespace this server's own terms live under. One spelling for all of
# them: a term only means anything if it means the same thing on every instance.
MOVIEBUFF_NS = "https://moviebuff.social/ns#"

# The context every document this server publishes carries — the activity as it
# is delivered and the note as it is served, which are the same note twice and
# were not saying the same thing.
#
# A property no context defines is a property a peer normalizing the document
# into JSON-LD drops, and what would be dropped here is the whole of what the
# note records: the work, the grade, the standing, the entry itself. Declaring a
# term a document does not happen to use costs it a line; leaving one out costs
# the entry. So there is one context, shared, rather than one per kind of
# activity — the way the last two got out of step with what was being sent.
AP_CONTEXT = [
    AS_NAMESPACE,
    {
        "moviebuff": MOVIEBUFF_NS,
        "movie": "moviebuff:movie",
        "movieAction": "moviebuff:movieAction",
        "rating": "moviebuff:rating",
        "review": "moviebuff:review",
        "tv": "moviebuff:tv",
        "watchState": "moviebuff:watchState",
        # Mastodon's term for a note folded under its summary; not in the
        # ActivityStreams context, so declared where it is used.
        "sensitive": "as:sensitive",
        # The entry broken into the pieces a catalogue files it under, and what
        # each piece says. The words are a catalogue's rather than this
        # server's, and no peer resolves them through a context — they are
        # declared under this namespace so that a reader which expands the
        # document keeps them, not to claim they were invented here.
        "relatedWith": "moviebuff:relatedWith",
        "withRegardTo": "moviebuff:withRegardTo",
        "status": "moviebuff:status",
        "value": "moviebuff:value",
        "best": "moviebuff:best",
        "worst": "moviebuff:worst",
        # A list, in the words NeoDB carries one in.
        "Shelf": "moviebuff:Shelf",
        "ShelfItem": "moviebuff:ShelfItem",
        "commentText": "moviebuff:commentText",
    },
]


def same_actor(one: str | None, other: str | None) -> bool:
    """Return whether two actor ids name the same actor.

    Compared as written, bar a trailing slash: an actor id is an opaque address
    and two that differ anywhere else are two different people.
    """
    if not one or not other:
        return False
    return one.rstrip("/") == other.rstrip("/")


def files_under(key_id: str, owner: str) -> bool:
    """Whether ``key_id`` is filed under the address of ``owner``.

    As a fragment of it (``…/users/bob#main-key``) or a path below it
    (``…/users/bob/main-key``): every server on the Fediverse files a key one of
    those two ways, and a key filed anywhere else could be anybody's.
    """
    bare = owner.rstrip("/")
    filed = key_id.split("#", 1)[0].rstrip("/")
    return filed == bare or filed.startswith(f"{bare}/")


def actor_spellings(actor_id: str) -> set[str]:
    """Return the two ways an actor id may be stored, for :func:`same_actor` in a query."""
    bare = actor_id.rstrip("/")
    return {bare, f"{bare}/"}


def holds(activity: FediActivity, remote_actor_id: str) -> bool:
    """Whether a send of ``activity`` ever landed on ``remote_actor_id``'s server."""
    return activity.reaches.filter(server=server_of(remote_actor_id)).exists()


def absolute_url(path: str) -> str:
    """Return an absolute HTTPS URL for ``path`` using ``ACTIVITYPUB_DOMAIN``.

    This ensures that local identifiers are absolute IRIs as required by
    ActivityStreams 2.0 §3.1.

    Parameters
    ----------
    path: str
        The path portion beginning with ``/``.
    """
    parsed = urlparse(settings.ACTIVITYPUB_DOMAIN)
    if parsed.scheme != "https" or not parsed.netloc:
        raise ImproperlyConfigured("ACTIVITYPUB_DOMAIN must be an https URL")
    origin = urlunparse(("https", parsed.netloc, "", "", "", ""))
    if not path.startswith("/"):
        path = "/" + path
    return f"{origin}{path}"


# The years a moment a peer wrote is kept within. PostgreSQL stores a moment past
# 9999 in UTC that no Python datetime can be read back as, and every page drawing
# the row would fail on it.
STORABLE_YEARS = (1900, 9998)


# What no column here can hold: a NUL, and a UTF-16 surrogate standing alone,
# which JSON can spell and UTF-8 cannot.
_UNSTORABLE = re.compile("[\x00\ud800-\udfff]")


def holds_unstorable_text(payload) -> bool:
    """Whether anything in ``payload``, keys included, is text no database here stores."""
    left = [payload]
    while left:
        value = left.pop()
        if isinstance(value, str):
            if _UNSTORABLE.search(value):
                return True
        elif isinstance(value, dict):
            left.extend(value.keys())
            left.extend(value.values())
        elif isinstance(value, list):
            left.extend(value)
    return False


def storable(moment: datetime) -> datetime | None:
    """Return an aware ``moment`` in UTC, or ``None`` when no database would give it back."""
    try:
        moment = moment.astimezone(UTC)
    except OverflowError:
        return None
    return moment if STORABLE_YEARS[0] <= moment.year <= STORABLE_YEARS[1] else None


def peer_moment(value) -> datetime | None:
    """Return the moment a peer wrote as one a database gives back, or ``None``.

    A moment without an offset is read as UTC. One that cannot be (``2026-02-30``)
    is no moment at all rather than an error escaping its caller.
    """
    if not isinstance(value, str):
        return None
    try:
        moment = parse_datetime(value)
    except ValueError:
        return None
    if moment is None:
        return None
    return storable(moment if moment.tzinfo is not None else moment.replace(tzinfo=UTC))


def normalize_ap_id(ap_id: str) -> str:
    """Normalize ActivityPub IDs for comparison.

    Lowercase the host and strip any trailing slash from the path while
    preserving the original scheme.
    """
    parsed = urlparse(ap_id)
    netloc = parsed.netloc.lower()
    path = parsed.path.rstrip("/")
    return urlunparse((parsed.scheme, netloc, path, parsed.params, parsed.query, parsed.fragment))


def address_in(value) -> str:
    """Return what a peer's field holds as a normalized address, or ``""`` if it holds none."""
    if not isinstance(value, str):
        return ""
    try:
        return normalize_ap_id(value)
    except ValueError:
        return ""


def _minted(note) -> object:
    return note.get("id") if isinstance(note, dict) else note


@contextmanager
def costing_only_the_note(note) -> Iterator[None]:
    """Keep what a stranger put in a post from taking down the page reading it.

    A note is whatever shape its server gave it, and it comes back on every page
    holding it for as long as it is on them: a feed anyone may open, a profile,
    the post itself. Whatever raises in here costs that step on that note.
    """
    try:
        yield
    except Exception:
        logger.exception("Could not read the post %.200r", _minted(note))


def read_each_note(read: Callable[[list], dict], notes: Iterable) -> dict:
    """Read a page of notes at once, and failing that one by one, losing only what raises.

    What is read at once is a query or two where one at a time is a query or two
    per card, so the second way is kept for a page that has a note it needs.
    """
    notes = list(notes)
    try:
        return read(notes)
    except Exception:
        logger.exception("Could not read a page of %d posts at once", len(notes))
    found: dict = {}
    for note in notes:
        with costing_only_the_note(note):
            found.update(read([note]))
    return found


def same_host_path(url_a: str, url_b: str) -> bool:
    """Check whether two URLs share the same host and path.

    The comparison is case-insensitive and ignores the URL scheme, port numbers
    and any trailing slash. This is useful when validating that an ActivityPub
    object refers to the expected local actor.
    """
    parsed_a = urlparse(url_a)
    parsed_b = urlparse(url_b)
    host_a = (parsed_a.hostname or "").lower()
    host_b = (parsed_b.hostname or "").lower()
    path_a = parsed_a.path.rstrip("/").lower()
    path_b = parsed_b.path.rstrip("/").lower()
    return host_a == host_b and path_a == path_b


def written_by(sender_id: str, obj) -> bool:
    """Whether a post is its sender's own: minted on their server and attributed to them.

    A signature says who sent an activity, not whose post it carries. A post
    naming another's address would take that post's place here, and the entry,
    the list or the answer filed under the address with it. Mastodon and Takahē
    refuse the same shape.
    """
    if not isinstance(obj, dict):
        return True
    note_id = obj.get("id")
    if note_id and not isinstance(note_id, str):
        return False
    try:
        if note_id and (
            not peer_link(note_id) or urlparse(note_id).hostname != urlparse(sender_id).hostname
        ):
            return False
        sender = normalize_ap_id(sender_id)
        authors = {normalize_ap_id(author) for author in _ids_named(obj.get("attributedTo"))}
    except ValueError:
        return False
    return not authors or sender in authors


def _ids_named(value) -> list[str]:
    """Return the ids a field names, bare, as an object, or as a list of either."""
    values = value if isinstance(value, list) else [value]
    named = []
    for item in values:
        if isinstance(item, dict):
            item = item.get("id")
        if isinstance(item, str) and item:
            named.append(item)
    return named


EVENT_TTLS = {
    "WATCHLIST_ADD": 600,
    "WATCHLIST_REMOVE": 600,
    "WATCHED_ENTRY": 300,
    "RATING_UPDATE": 120,
    "REVIEW_UPDATE": 120,
}


def should_publish_event(actor_id: int, kind: str, movie_id: int) -> bool:
    """Return ``True`` if an event should be published.

    Uses a short-lived cache to avoid spamming when a user quickly toggles
    the same action. The cache key is stable per actor, event kind and movie.
    """
    ttl = EVENT_TTLS.get(kind, 60)
    key = f"fedi:event:{actor_id}:{kind}:{movie_id}"
    return cache.add(key, True, ttl)


def ensure_note_collections(activity: FediActivity) -> bool:
    r"""Ensure Note activities expose ``likes`` and ``shares`` Collections.

    ActivityPub §5.7 and §5.8 require that `Note` objects include ``likes`` and
    ``shares`` properties referencing their corresponding :term:`Collection`\s.
    Older activities may lack these fields; when missing we add empty Collections
    as permitted by ActivityPub.

    Parameters
    ----------
    activity: :class:`FediActivity`
        Activity carrying a ``Note`` object.

    Returns
    -------
    bool
        ``True`` if the payload was modified.
    """

    obj = activity.payload.get("object")
    if not isinstance(obj, dict):
        return False
    note_id = obj.get("id")
    if not note_id:
        return False

    changed = False
    if "likes" not in obj:
        obj["likes"] = {"id": f"{note_id}/likes", "type": "Collection"}
        changed = True
    if "shares" not in obj:
        obj["shares"] = {"id": f"{note_id}/shares", "type": "Collection"}
        changed = True
    if changed:
        activity.payload["object"] = obj
        activity.save(update_fields=["payload", "updated_at"])
    return changed


def ensure_movie(*, tmdb_id=None, imdb_id=None, **defaults) -> Movie:
    """Return a local :class:`Movie`, creating it if necessary.

    The function looks up an existing ``Movie`` by ``tmdb_id`` or ``imdb_id`` and
    only stores the identifiers if present. Additional ``defaults`` are passed to
    :func:`Movie.objects.create` when a new record is needed.
    """
    qs = Movie.objects.all()
    movie = None
    if tmdb_id is not None:
        movie = qs.filter(tmdb_id=tmdb_id).first()
    if movie is None and imdb_id:
        movie = qs.filter(imdb_id=imdb_id).first()
    if movie is None:
        # Persist the IDs if provided
        create_defaults = dict(defaults)
        if tmdb_id is not None:
            create_defaults["tmdb_id"] = tmdb_id
        if imdb_id:
            create_defaults["imdb_id"] = imdb_id
        movie = _create_or_reread(create_defaults, tmdb_id)
    elif imdb_id and not movie.imdb_id:
        movie.imdb_id = imdb_id
        movie.save(update_fields=["imdb_id"])
    return movie


def _create_or_reread(create_defaults, tmdb_id) -> Movie:
    """Catalogue the film, or return the one another delivery just catalogued.

    Looking a film up and then creating it is two statements, and an inbox runs
    them for several notes at once: two deliveries naming the same film each find
    nothing and each insert. ``Movie.tmdb_id`` is unique, so the second insert is
    refused rather than silently doubling the catalogue — losing that race is the
    normal outcome, not a failure, and the film the winner filed is the answer.

    The savepoint is what makes the recovery possible: an ``IntegrityError``
    leaves the surrounding transaction unusable without one.
    """
    try:
        with transaction.atomic():
            return Movie.objects.create(**create_defaults)
    except IntegrityError:
        if tmdb_id is None:
            raise
        movie = Movie.objects.filter(tmdb_id=tmdb_id).first()
        if movie is None:
            raise
        return movie


MOVIEBUFF_HOST_TTL = 3600


def advertises_moviebuff(data: dict) -> bool:
    """Return ``True`` if a NodeInfo document names MovieBuff as its software.

    Matched case-insensitively: MovieBuff advertised ``MovieBuff`` before the
    name was lowercased to satisfy the NodeInfo schema (``^[a-z0-9-]+$``), so a
    peer running either side of that change has to keep resolving.
    """
    name = data.get("software", {}).get("name")
    return isinstance(name, str) and name.lower() == "moviebuff"


def advertises_catalogue(data: dict) -> bool:
    """Return ``True`` if a NodeInfo document says the server keeps a catalogue.

    ``neodb`` in ``protocols`` is the token a film and TV catalogue advertises
    to be recognised as one — NeoDB's own, and this server's beside it. What it
    buys a peer is the reading of its entries: a server that speaks it says what
    somebody did with a work in terms this one can file.
    """
    protocols = data.get("protocols")
    return isinstance(protocols, list) and "neodb" in protocols


def _nodeinfo_href(links) -> str:
    """Return the newest NodeInfo document a server's discovery names.

    2.1 by preference and 2.0 when that is all there is — which is all NeoDB
    offers, so a server looking only for the newer one decides that a running
    catalogue is not one.
    """
    found = {}
    for link in links if isinstance(links, list) else []:
        href = link.get("href") if isinstance(link, dict) else None
        rel = str(link.get("rel", "")) if isinstance(link, dict) else ""
        if not isinstance(href, str) or not href:
            continue
        for version in ("2.1", "2.0"):
            if rel.endswith(f"/{version}"):
                found.setdefault(version, href)
    return found.get("2.1") or found.get("2.0", "")


def _dialled_document(url: str, *, headers: dict, timeout: float):
    """GET ``url`` at an address it has been checked at, and return the JSON it answers.

    The short way to the rule for a caller with no redirects to walk: judge the
    name, then dial what was judged rather than ask the name again on the way
    out (:mod:`moviebuff.dialling`). A url whose addresses cannot all be checked
    is not fetched at all, and says so the way a fetch says anything — by
    raising, so a caller that already handles an unreachable peer handles this.

    Read as every other peer's document is, capped as it is decoded
    (:func:`read_capped`): a body past the cap raises :class:`ValueError`, as
    one that is not JSON does.
    """
    addresses = checked_addresses(url)
    if not addresses:
        raise requests.exceptions.InvalidURL(f"Refusing to fetch {url}")
    response = dialling.get(
        url,
        addresses,
        headers=headers,
        timeout=timeout,
        within=timeout + FETCH_BODY_SECONDS,
        stream=True,
    )
    try:
        response.raise_for_status()
        body = read_capped(response, FETCH_MAX_BYTES, seconds=FETCH_BODY_SECONDS)
    finally:
        response.close()
    if len(body) > FETCH_MAX_BYTES:
        raise ValueError(f"{url} answered more than {FETCH_MAX_BYTES} bytes")
    return json.loads(body)


def nodeinfo_of_host(host: str, endpoint: str = "") -> dict:
    """Return a server's NodeInfo document, or an empty one when it has none.

    Kept whole rather than read down to one answer on the way in: what a peer
    says about itself is asked several questions — which software it runs, and
    whether it keeps a catalogue — and fetching the same document once per
    question is a request a peer does not owe us.
    """
    cache_key = f"fedi:nodeinfo:{host}"
    cached = cache.get(cache_key)
    if cached is not None:
        return cached

    headers = {
        "Accept": "application/json",
        "User-Agent": settings.ACTIVITYPUB_USER_AGENT,
    }
    document = {}
    try:
        if not endpoint:
            well_known = f"https://{host}/.well-known/nodeinfo"
            found = _dialled_document(well_known, headers=headers, timeout=3)
            endpoint = _nodeinfo_href(found.get("links") if isinstance(found, dict) else None)
        if endpoint:
            # The second hop is an address the peer wrote, in its own document or
            # in its actor, and it is the reason this function is on the list of
            # doors out of here. It is checked on its own terms — scheme and
            # every address it resolves to — rather than on the strength of the
            # host that named it.
            read = _dialled_document(endpoint, headers=headers, timeout=3)
            document = read if isinstance(read, dict) else {}
    except (requests.RequestException, ValueError, KeyError, RecursionError):
        document = {}
    cache.set(cache_key, document, MOVIEBUFF_HOST_TTL)
    if document:
        from fedi.models import server_of
        from fedi.services.servers import software_read

        software_read(server_of(f"https://{host}"), document)
    return document


def _actor_nodeinfo(actor_id: str, data: dict) -> dict:
    """Return the NodeInfo document of the server an actor lives on."""
    host = urlparse(actor_id).hostname or ""
    endpoint = (data.get("endpoints") or {}).get("nodeinfo")
    return nodeinfo_of_host(host, endpoint if isinstance(endpoint, str) else "")


def is_moviebuff_actor(actor_id: str, data: dict) -> bool:
    """Return ``True`` if the remote actor advertises MovieBuff."""
    return advertises_moviebuff(_actor_nodeinfo(actor_id, data))


def is_catalogue_actor(actor_id: str, data: dict) -> bool:
    """Return ``True`` if the remote actor's server keeps a catalogue of works."""
    return advertises_catalogue(_actor_nodeinfo(actor_id, data))


class HttpSignatureError(Exception):
    """Raised when an HTTP signature cannot be verified.

    ``status`` is what the peer answered, when the failure came of asking it
    something and it answered at all. A caller that has to tell a server saying
    "nobody by that name" from one saying nothing whatever needs the difference,
    and the text of the exception is not somewhere to go looking for it.
    """

    def __init__(self, *args, status: int | None = None):
        super().__init__(*args)
        self.status = status


def signed_get(
    url: str,
    *,
    headers: dict | None = None,
    timeout: float = 10.0,
    addresses: list[str] | None = None,
    signer: FediActor | FediInstanceActor | None = None,
    signed: bool = True,
    within: float | None = None,
    **kwargs,
):
    """GET ``url``, signed by ``signer`` or, for nobody in particular, by the server itself.

    Every fetch of ours is signed unless ``signed`` says otherwise or
    ``FEDI_SIGNED_FETCH_ENABLED`` is off: a peer that reads only signed
    requests — GoToSocial, a Mastodon in authorized fetch — reads us as nobody
    otherwise. The response says who signed it (``signed_by``), which is who
    whatever it holds was shown to.

    ``addresses`` are the ones a caller has already checked for this url. Given
    them, the socket goes to one of those rather than to whatever the name
    answers at the moment of dialling — see :mod:`moviebuff.dialling`. Without them
    the name is resolved again by ``requests``, which is all an address this
    server wrote itself needs, and not enough for one out of a payload.

    ``within`` bounds a pinned exchange as a whole, headers and body, in seconds
    (:func:`moviebuff.dialling.request`).
    """
    headers = dict(headers or {})
    signing = signed and settings.FEDI_SIGNED_FETCH_ENABLED
    if signing:
        signer = signer or FediInstanceActor.current()
        headers.update(build_signed_headers(signer, url, b"", method="get")[0])
    response = _plain_get(url, headers, timeout, addresses, within, **kwargs)
    if signing and response.status_code == 401 and urlparse(url).query:
        # Some servers check a signature against the path alone, query left off.
        response.close()
        headers.update(build_signed_headers(signer, url, b"", method="get", query=False)[0])
        response = _plain_get(url, headers, timeout, addresses, within, **kwargs)
    response.signed_by = signer.actor_id if signing else None
    return response


def _plain_get(url, headers, timeout, addresses, within, **kwargs):
    if addresses:
        return dialling.get(
            url, addresses, headers=headers, timeout=timeout, within=within, **kwargs
        )
    return requests.get(url, headers=headers, timeout=timeout, **kwargs)


# An address lifted out of a payload can name this host's own network as easily
# as a peer's, so what a fetch may reach and bring back is bounded.
FETCH_TIMEOUT_S = 5.0
FETCH_MAX_BYTES = 256 * 1024
# A timeout bounds each read from the socket, not the body: a peer sending a
# byte at a time would otherwise hold a worker for as long as it pleased. The
# whole exchange, headers included, gets the timeout and this on top.
FETCH_BODY_SECONDS = 20.0


def read_capped(response, limit: int, *, seconds: float) -> bytes:
    """Return the decoded body of a streamed ``response``, up to ``limit + 1`` bytes.

    Decoded as it arrives and only so far, so that a small compressed body is
    never inflated past what is kept; and read for ``seconds`` at most, which
    raises :class:`requests.Timeout`. An answer cut short or that does not
    decode raises a :class:`requests.RequestException` too.
    """
    deadline = time.monotonic() + seconds
    body = bytearray()
    try:
        while len(body) <= limit:
            if time.monotonic() > deadline:
                raise requests.Timeout(f"The body took more than {seconds} s")
            chunk = response.raw.read1(limit + 1 - len(body), decode_content=True)
            if not chunk:
                break
            body += chunk
    except urllib3.exceptions.HTTPError as exc:
        raise requests.RequestException(str(exc)) from exc
    return bytes(body)


# An actor is fetched on the critical path of verifying an inbound signature, and
# a peer under load is slower than one serving a note, so this one keeps the
# longer patience it always had.
ACTOR_FETCH_TIMEOUT_S = 10.0

# A signing key changes about never, and fetching one costs a request to the
# peer's server while ours is held open waiting on it. Uncached, a boost is
# enough to bring a server down on its own: a few hundred peers arrive at once,
# each signed request spends most of its time dialling out, and the workers are
# all busy waiting. Cached, a burst from one server costs a single fetch.
ACTOR_CACHE_TTL_S = getattr(settings, "FEDI_ACTOR_CACHE_TTL", 3600)

# A peer answering "not here, one door along" is ordinary HTTP, and on every
# server built on Django — NeoDB and Takahé among them — it is the answer to the
# same address written without the slash on the end: actors, notes and the
# collections hanging off them alike. Refusing it costs us the whole of those
# servers, so the chain is walked rather than refused, and bounded because a
# chain nobody bounds is a peer deciding how long we wait.
MAX_REDIRECTS = 3
REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})


def _follow_to_the_document(
    url: str,
    *,
    headers: dict,
    timeout: float,
    addresses: list[str],
    across_hosts: bool = False,
    signed: bool = True,
    signer=None,
    raise_unavailable: bool = False,
    reads: HostBudget = HOST_BUDGET,
):
    """Dial ``url``, walk any redirect it answers, and return ``(response, url)``.

    The chain is walked here rather than handed to ``requests`` because
    ``requests`` re-runs none of this on the address it ends up dialling: not the
    check that the host is on the public internet, not the scheme, and not the
    signature, which is built for one host and one path and would travel verbatim
    to whatever the next hop turns out to be.

    The walk stays on the host that was asked for. A server saying "the same
    thing, with a slash" is the redirect this exists to follow; a server saying
    "that account is over there" is a claim about who somebody is, and only the
    server whose name is in the address gets to make it.

    That one host is why ``addresses`` covers the whole walk: they were checked
    for the address the caller was given, and every hop is that same host at a
    path of its own.

    ``across_hosts`` is for the one question where handing it on *is* the answer
    rather than a claim: WebFinger, where a domain's whole reply can be "the
    account you are asking about is kept over there" (RFC7033 §3.1, and how a
    split-domain setup works). The hop is still not taken on trust — the new host
    is checked in its own right and dialled at its own addresses, because nothing
    the first host said about the second is worth anything.

    The whole walk, the document's headers and body included, is over within
    ``timeout`` and ``FETCH_BODY_SECONDS``.
    """
    stayed_with = urlparse(url).hostname
    walked = set()
    ends = time.monotonic() + timeout + FETCH_BODY_SECONDS
    for _ in range(MAX_REDIRECTS + 1):
        if url in walked:
            raise requests.TooManyRedirects(f"Redirect loop at {url}")
        walked.add(url)
        response = signed_get(
            url,
            headers=headers,
            timeout=timeout,
            allow_redirects=False,
            stream=True,
            addresses=addresses,
            signed=signed,
            signer=signer,
            within=max(ends - time.monotonic(), 0),
        )
        if response.status_code not in REDIRECT_STATUSES:
            if 200 <= response.status_code < 300:
                from fedi.services.servers import fetched_from

                fetched_from(url)
            return response, url
        # Read as latin-1 and written as UTF-8, the way `requests` reads one:
        # `http.client` hands every header back decoded the wrong way round.
        location = response.headers.get("Location") or ""
        location = location.encode("latin1", "ignore").decode("utf8", "ignore")
        response.close()
        try:
            moved_to = urljoin(url, location)
        except ValueError as exc:
            raise requests.exceptions.InvalidURL(f"Unreadable redirect from {url}") from exc
        if urlparse(moved_to).hostname != stayed_with:
            if not across_hosts:
                raise requests.TooManyRedirects(f"{url} points off its own host")
            addresses = checked_addresses(moved_to)
            if not addresses:
                raise requests.exceptions.InvalidURL(f"Refusing to follow {url} to {moved_to}")
            stayed_with = urlparse(moved_to).hostname
        elif not checked_addresses(moved_to, raise_unavailable=raise_unavailable, reads=reads):
            raise requests.exceptions.InvalidURL(f"Refusing to follow {url} to {moved_to}")
        url = moved_to
    raise requests.TooManyRedirects(f"More than {MAX_REDIRECTS} redirects from {url}")


def checked_addresses(
    url: str, *, raise_unavailable: bool = False, reads: HostBudget = HOST_BUDGET
) -> list[str]:
    """Return the addresses ``url`` may be dialled at, or none when it is refused.

    Every address the name resolves to has to be public: one A record pointing
    inside is enough to make the request useful to an attacker, and a name is
    judged on all of its records rather than on the one that happens to be tried
    first.

    What comes back is the list itself, because a check is only half of this.
    The other half is dialling what was checked instead of asking the name again
    on the way out — the same name can answer twice and mean it differently, and
    the second answer is the one a connection would use. See
    :mod:`moviebuff.dialling`, and hand these to :func:`signed_get`.

    A server the moderators suspended is refused here too, which is what keeps
    every fetch and every delivery away from it (:class:`FediDomainBlock`).

    ``raise_unavailable`` raises :class:`PeerUnavailable` when the resolver could
    not say for now, leaving the address alone in ``reads``. A name it says does not
    exist is refused like any other.
    """
    if "\\" in url:
        # requests ends the host at a backslash and urlparse does not: the host
        # checked here would not be the host the request goes to.
        return []
    try:
        parsed = urlparse(url)
        host, port = parsed.hostname, parsed.port
    except ValueError:
        # A bracket that does not hold an IPv6 address, or a port that is not
        # a number: no server to check, so none to reach.
        return []
    if parsed.scheme != "https" or not host:
        return []
    if domain_block_of(host) == FediDomainBlock.Severity.SUSPEND:
        return []
    try:
        infos = socket.getaddrinfo(host, port or 443, proto=socket.IPPROTO_TCP)
    except socket.gaierror as exc:
        if raise_unavailable and exc.errno == socket.EAI_AGAIN:
            raise _left_alone(reads, authority_of(url), "resolver") from exc
        return []
    except (UnicodeError, ValueError):
        return []
    if not infos:
        return []
    checked = []
    for info in infos:
        try:
            address = ipaddress.ip_address(info[4][0])
        except ValueError:
            return []
        if not address.is_global or address.is_multicast:
            return []
        if str(address) not in checked:
            checked.append(str(address))
    return checked


def is_public_https_url(url: str) -> bool:
    """Return whether ``url`` names a host on the public internet over HTTPS."""
    return bool(checked_addresses(url))


# It did answer, with a walk that goes nowhere or an address nobody can dial.
_ANSWERED_AFTER_ALL = (requests.TooManyRedirects, requests.exceptions.InvalidURL)


class PeerUnavailable(Exception):
    """A server could not say what stands at an address: down, failing, or slowing us.

    Not an answer about the address, so whoever asked keeps the question open
    rather than recording that nothing stands there. ``asked_nothing`` says no
    request went out to find this out.
    """

    def __init__(self, reason: str = "", *, asked_nothing: bool = False):
        super().__init__(reason)
        self.asked_nothing = asked_nothing


def _left_alone(reads: HostBudget, authority: str, reason: str) -> PeerUnavailable:
    """Return the failure to raise, with nothing asked of ``authority`` for a while."""
    reads.hold(authority)
    return PeerUnavailable(reason)


def _seconds_asked_for(response) -> int:
    """Return how long a ``Retry-After`` wants, in either of its spellings (RFC 9110 §10.2.3)."""
    value = (response.headers.get("Retry-After") or "").strip()
    try:
        if value.isdigit():
            return int(value)
        return int(parsedate_to_datetime(value).timestamp() - time.time())
    except (TypeError, ValueError, OverflowError, OSError):
        return 0


def _not_answering_for_now(status: int) -> bool:
    """Whether a status asks to be asked later, or is a server failing as a whole.

    Any 5xx, not only the standard ones: a proxy in front of a server that is down
    says so in numbers of its own (Cloudflare's 520 to 530).
    """
    return status in (408, 425, 429) or status >= 500


def _says_leave_the_server_alone(status: int) -> bool:
    """Whether a status is about the server, and not only about what was asked of it.

    A 500 can come from one path. A gateway's answer means nothing is behind it.
    """
    return status == 429 or status >= 502


def _host_in(url: str) -> str:
    try:
        return urlparse(url).hostname or ""
    except ValueError:
        return ""


def fetch_ap_object(
    url: str,
    *,
    signer: FediActor | None = None,
    raise_unavailable: bool = False,
    named_from: str = "",
) -> dict | None:
    """Fetch an ActivityStreams object a remote payload pointed at.

    Asked as ``signer`` when given — a member the object is for — and as the
    server otherwise.

    ``raise_unavailable`` raises :class:`PeerUnavailable` for a failure that says
    nothing about the document, a resolver that could not say among them; otherwise
    every failure gives ``None``. What a server answered itself (a 404, a refusal, a
    document that does not parse) stays ``None``, as does an address this server will
    not dial. It is for a read one peer's words set off, as many times as a page of
    them has notes, so it also draws on a budget, by the request and by the time its
    answer took, and an address that could not answer is not asked again for a while:
    while either stands it raises the same way with no request made. ``named_from`` is
    the address of those words, and what it draws on is
    :func:`~fedi.services.host_budget.budget_for`'s to say: nobody's naming spends what
    another site's own accounts need.

    A redirect names a second address the check above never saw, so the chain is
    walked one hop at a time and each address checked in its turn — see
    :func:`_follow_to_the_document`.
    """
    host, authority = _host_in(url), authority_of(url)
    reads = budget_for(url, named_from)
    if raise_unavailable and reads.is_held(authority):
        raise PeerUnavailable("held", asked_nothing=True)
    addresses = checked_addresses(url, raise_unavailable=raise_unavailable, reads=reads)
    if not addresses:
        log_evt("remote.object.refused", target_url=url)
        return None
    if raise_unavailable and not reads.consume(host)[0]:
        raise PeerUnavailable("budget", asked_nothing=True)
    started = time.monotonic()
    headers = {
        "Accept": AP_ACCEPT,
        "User-Agent": settings.ACTIVITYPUB_USER_AGENT,
    }
    try:
        response, url = _follow_to_the_document(
            url,
            headers=headers,
            timeout=FETCH_TIMEOUT_S,
            addresses=addresses,
            signer=signer,
            raise_unavailable=raise_unavailable,
            reads=reads,
        )
        # Read as a stream, so the connection stays ours until it is given back.
        # Left open it is not returned to the pool and not closed either, and a
        # worker that reads a few thousand documents runs out of sockets.
        try:
            if response.status_code != 200:
                log_evt("remote.object.failed", target_url=url, status=response.status_code)
                if raise_unavailable and _not_answering_for_now(response.status_code):
                    if _says_leave_the_server_alone(response.status_code):
                        reads.hold(authority, asked=_seconds_asked_for(response))
                    raise PeerUnavailable(f"HTTP {response.status_code}")
                return None
            body = read_capped(response, FETCH_MAX_BYTES, seconds=FETCH_BODY_SECONDS)
        finally:
            response.close()
    except (requests.RequestException, OSError) as exc:
        log_evt("remote.object.failed", target_url=url, error_message=str(exc))
        if raise_unavailable and not isinstance(exc, _ANSWERED_AFTER_ALL):
            raise _left_alone(reads, authority, type(exc).__name__) from exc
        return None
    finally:
        if raise_unavailable:
            reads.charge(host, time.monotonic() - started)
    if len(body) > FETCH_MAX_BYTES:
        log_evt("remote.object.too_large", target_url=url)
        return None
    try:
        data = json.loads(body)
    except (ValueError, RecursionError):
        log_evt("remote.object.unreadable", target_url=url)
        return None
    return as_fetched(data, response.signed_by) if isinstance(data, dict) else None


def is_activitypub_media_type(value: str) -> bool:
    """Return whether a ``Content-Type`` value, or one ``Accept`` range, names ActivityStreams.

    ActivityPub §3.2 makes ``application/activity+json`` and the profiled
    ``application/ld+json`` equivalent. A JSON-LD profile is a space-separated
    list, so the ActivityStreams one only has to be among them.
    """
    media_type, params = parse_header_parameters(value)
    if media_type == "application/activity+json":
        return True
    return media_type == "application/ld+json" and AS_NAMESPACE in params.get("profile", "").split()


def wants_activitypub(request) -> bool:
    """Return whether the client asked for the ActivityStreams representation.

    ActivityPub §3.2 requires the ActivityStreams representation when ``Accept``
    carries the profiled ``application/ld+json``, and recommends it for
    ``application/activity+json``.
    """
    accept = request.META.get("HTTP_ACCEPT", "")
    return any(is_activitypub_media_type(media_range) for media_range in accept.split(","))


def webfinger_document(host: str, resource: str, *, timeout: float = 10.0) -> tuple[int, dict]:
    """Ask ``host`` about ``resource`` and return ``(status, document)``.

    The one place a WebFinger question is put on the wire, because there were two
    and only one of them could be fixed at a time. A host is asked at addresses
    that have been checked and dialled as checked (:mod:`moviebuff.dialling`):
    the name here is typed by a member into a search box, so it is exactly the
    kind of name that can be made to answer about somebody else's network.

    A redirect is walked rather than handed to ``requests``, and it may leave the
    host — that is what a delegating domain answers — but the host it leaves for
    is checked in its own right first.

    The document comes back empty when the answer was not one. Transport
    failures, and a refusal to ask at all, are raised as ``requests`` exceptions,
    which is what both callers already turn into their own way of saying the
    server could not be asked.

    What comes back is read as every other peer's document is, capped as it is
    decoded (:func:`read_capped`); a body past the cap is no document.
    """
    url = f"https://{host}/.well-known/webfinger?{urlencode({'resource': resource})}"
    addresses = checked_addresses(url)
    if not addresses:
        raise requests.exceptions.InvalidURL(f"Refusing to ask {host} about {resource}")
    headers = {
        "Accept": "application/jrd+json",
        "User-Agent": settings.ACTIVITYPUB_USER_AGENT,
    }
    # Unsigned: WebFinger is not ActivityStreams, and a server answers it to anyone.
    response, _ = _follow_to_the_document(
        url,
        headers=headers,
        timeout=timeout,
        addresses=addresses,
        across_hosts=True,
        signed=False,
    )
    status = response.status_code
    try:
        if status != 200:
            return status, {}
        body = read_capped(response, FETCH_MAX_BYTES, seconds=FETCH_BODY_SECONDS)
    finally:
        response.close()
    if len(body) > FETCH_MAX_BYTES:
        return status, {}
    try:
        document = json.loads(body)
    except (ValueError, RecursionError):
        return status, {}
    return status, document if isinstance(document, dict) else {}


# What an account can call itself (ActivityStreams 2.0 Vocabulary §2, Actor
# Types). Anything else is an object, however it came to be read as an account.
ACTOR_TYPES = frozenset({"Person", "Service", "Group", "Organization", "Application"})


def is_actor_type(kind: object) -> bool:
    """Return whether an object's ``type`` makes it an actor.

    JSON-LD lets ``type`` be a list, and one that names an actor type among
    others is still an actor.
    """
    kinds = kind if isinstance(kind, list) else [kind]
    return any(isinstance(each, str) and each in ACTOR_TYPES for each in kinds)


def fetch_actor(actor_id: str) -> dict:
    """Fetch a remote actor and return its JSON data.

    The address is one a stranger put in the ``keyId`` of a header, so it is
    checked and the answer is bounded exactly as for any other address out of a
    payload, redirects included — see :func:`_follow_to_the_document`.

    Whatever answers at that address speaks for its host, so the answer has to
    be served as ActivityStreams and be an actor. A server that keeps what its
    users upload under its own name serves their JSON too, as ``application/json``
    or an unprofiled ``application/ld+json``: read as an actor, a file anyone can
    put there would sign as an account of that server. Mastodon refuses the same.
    """
    addresses = checked_addresses(actor_id)
    if not addresses:
        log_evt("actor.fetch.refused", remote_actor=actor_id, target_url=actor_id)
        raise HttpSignatureError(f"Refusing to fetch actor {actor_id}")
    headers = {
        "Accept": AP_ACCEPT,
        "User-Agent": settings.ACTIVITYPUB_USER_AGENT,
    }
    log_evt(
        "actor.fetch.start",
        remote_actor=actor_id,
        target_url=actor_id,
        timeout_s=ACTOR_FETCH_TIMEOUT_S,
    )
    start = time.monotonic()
    error_class = error_msg = None
    try:
        response, _read_from = _follow_to_the_document(
            actor_id, headers=headers, timeout=ACTOR_FETCH_TIMEOUT_S, addresses=addresses
        )
        # See `fetch_ap_object`: a streamed answer holds its connection until it
        # is closed, whichever way this block is left.
        try:
            status = response.status_code
            response.raise_for_status()
            # `raise_for_status` lets a 3xx through, and one that reaches here is
            # a chain that ran past its bound rather than a body meant as an
            # actor.
            if status != 200:
                raise requests.HTTPError(f"status {status}", response=response)
            content_type = response.headers.get("Content-Type", "")
            if not is_activitypub_media_type(content_type):
                log_evt(
                    "actor.fetch.not_activitystreams",
                    remote_actor=actor_id,
                    target_url=actor_id,
                    content_type=content_type,
                )
                raise HttpSignatureError(f"Not served as an actor: {actor_id}", status=status)
            body = read_capped(response, FETCH_MAX_BYTES, seconds=FETCH_BODY_SECONDS)
        finally:
            response.close()
    except (requests.RequestException, OSError) as exc:
        status = getattr(getattr(exc, "response", None), "status_code", None)
        error_class = exc.__class__.__name__
        error_msg = str(exc)
        elapsed_ms = int((time.monotonic() - start) * 1000)
        log_evt(
            "actor.fetch.result",
            remote_actor=actor_id,
            status=status,
            ok=False,
            elapsed_ms=elapsed_ms,
            error_type=error_class,
            error_message=error_msg,
        )
        msg = f"Error fetching actor {actor_id}: {exc}"
        raise HttpSignatureError(msg, status=status) from exc
    if len(body) > FETCH_MAX_BYTES:
        log_evt("actor.fetch.too_large", remote_actor=actor_id, target_url=actor_id)
        raise HttpSignatureError(f"Actor document too large: {actor_id}", status=status)
    try:
        data = json.loads(body)
    except (ValueError, RecursionError) as exc:
        log_evt("actor.fetch.unreadable", remote_actor=actor_id, target_url=actor_id)
        raise HttpSignatureError(f"Unreadable actor {actor_id}", status=status) from exc
    if not isinstance(data, dict):
        log_evt("actor.fetch.unreadable", remote_actor=actor_id, target_url=actor_id)
        raise HttpSignatureError(f"Unreadable actor {actor_id}", status=status)
    if not is_actor_type(data.get("type")):
        log_evt("actor.fetch.not_an_actor", remote_actor=actor_id, target_url=actor_id)
        raise HttpSignatureError(f"Not an actor: {actor_id}", status=status)
    elapsed_ms = int((time.monotonic() - start) * 1000)
    log_evt(
        "actor.fetch.result",
        remote_actor=actor_id,
        status=status,
        ok=True,
        elapsed_ms=elapsed_ms,
    )
    return data


REMOTE_ALLOWED_TAGS = ["a", "b", "i", "em", "strong", "p", "br", "span"]
REMOTE_ALLOWED_ATTRS = {
    "a": ["href", "rel", "class"],
    "span": ["class", "translate"],
}


def sanitize_remote_html(html) -> str:
    """Return remote HTML reduced to the allowlist. Remote markup is user input."""
    kept = markup_within_reach(html if isinstance(html, str) else "")
    if not holds_too_much_in_tags(kept):
        drawn = bleach.clean(kept, tags=REMOTE_ALLOWED_TAGS, attributes=REMOTE_ALLOWED_ATTRS)
        if len(drawn) <= PEER_MARKUP_MOST_DRAWN:
            return drawn
    # Words alone have nothing to rebuild: at most 4 characters for each one kept.
    return bleach.clean(kept, tags=set(), strip=True)


def inbox_for(actor_data: dict) -> str:
    """Return the inbox to deliver to, preferring the personal one (ActivityPub §7)."""
    endpoints = actor_data.get("endpoints") or {}
    return actor_data.get("inbox") or endpoints.get("sharedInbox") or ""


def parse_signature_header(header: str) -> dict:
    parts = header.split(",")
    params = {}
    for part in parts:
        if "=" not in part:
            continue
        k, v = part.strip().split("=", 1)
        params[k] = v.strip('"')
    return params


def _actor_cache_key(actor_id: str) -> str:
    """Return the cache key holding a peer's actor document."""
    return f"fedi:actor:{hashlib.sha256(actor_id.encode()).hexdigest()}"


def forget_cached_actor(actor_id: str) -> None:
    """Drop the cached copy of a peer's actor document.

    Called when the peer says it has changed, so the next reader fetches the
    document rather than being handed the name and picture it has just replaced.
    """
    cache.delete(_actor_cache_key(actor_id))


def cached_actor(actor_id: str, *, refresh: bool = False) -> tuple[dict, bool]:
    """Return a peer's actor document, and whether it came from the cache.

    Only a document that was fetched is cached; a failure is left uncached so a
    peer that was briefly unreachable is not written off for the hour.
    """
    key = _actor_cache_key(actor_id)
    if not refresh:
        known = cache.get(key)
        if known is not None:
            return known, True
    actor_data = fetch_actor(actor_id)
    cache.set(key, actor_data, ACTOR_CACHE_TTL_S)
    return actor_data, False


def signed_host_spellings() -> list[str]:
    """Return how a peer may have written our host in what it signed.

    Ours, whatever the request says it was sent to: a signature made for another
    server must not be good here. Lower-cased, and with its port and without it
    when the port is not the default one, since servers differ on keeping it.
    """
    parsed = urlparse(settings.ACTIVITYPUB_DOMAIN)
    hostname = (parsed.hostname or "").lower()
    if parsed.port and parsed.port != {"https": 443, "http": 80}.get(parsed.scheme):
        return [f"{hostname}:{parsed.port}", hostname]
    return [hostname]


def signed_string(
    request: HttpRequest,
    headers_list: list[str],
    *,
    host: str,
    content_type: str | None = None,
    target: str | None = None,
) -> str:
    """Return the string a signature over ``headers_list`` covers (draft-cavage-12 §2.3).

    ``target`` is the path the request line is read with, its own by default.
    """
    parts = []
    for header in headers_list:
        if header == "(request-target)":
            value = f"{request.method.lower()} {target or request.get_full_path()}"
        elif header == "host":
            value = host
        elif header == "content-type" and content_type is not None:
            value = content_type
        else:
            value = request.headers.get(header)
            if value is None:
                raise HttpSignatureError(f"Missing header {header}")
        parts.append(f"{header}: {value}")
    return "\n".join(parts)


def _signed_string_candidates(request, headers_list) -> list[str]:
    """Return the strings the peer may have signed, the likeliest first.

    Some servers sign ``Content-Type`` without the optional charset parameter.
    ActivityStreams 2.0 §3.1 makes UTF-8 the default, so both readings are
    honest and both are tried.
    """
    content_types = [None]
    content_type = request.headers.get("Content-Type", "")
    if "content-type" in headers_list and "charset=" in content_type.lower():
        content_types.append(
            "; ".join(
                part.strip()
                for part in content_type.split(";")
                if not part.strip().lower().startswith("charset=")
            )
        )
    return [
        signed_string(request, headers_list, content_type=kind, host=host)
        for host in signed_host_spellings()
        for kind in content_types
    ]


# The largest key a signature is checked against: past it, checking costs more
# than a request is worth, and no server in the Fediverse mints one.
MAX_KEY_BITS = 4096


def _key_signed(actor_data: dict, signature: bytes, candidates: list[str]) -> bool:
    """Return whether the actor's published key signed any of ``candidates``."""
    pem = (actor_data.get("publicKey") or {}).get("publicKeyPem")
    return key_signed(pem, signature, candidates)


def key_signed(pem: str | None, signature: bytes, candidates: list[str]) -> bool:
    """Return whether the RSA key in ``pem`` signed any of ``candidates``.

    RSA with SHA-256 is what every signature on the Fediverse is made with, and
    the only thing checked here: a key of any other kind signed nothing.
    """
    if not pem:
        return False
    try:
        public_key = load_pem_public_key(pem.encode())
    except (ValueError, TypeError, UnsupportedAlgorithm):
        return False
    if not isinstance(public_key, rsa.RSAPublicKey) or public_key.key_size > MAX_KEY_BITS:
        return False
    for candidate in candidates:
        try:
            public_key.verify(
                signature,
                candidate.encode(),
                padding.PKCS1v15(),
                hashes.SHA256(),
            )
        except InvalidSignature:
            continue
        return True
    return False


# What a delivery has to have signed: the request, so it cannot be replayed at
# another address; the body, through its digest; and the date, so it cannot be
# replayed later.
SIGNED_POST_HEADERS = frozenset({"(request-target)", "digest", "date"})


def verify_http_signature(
    request: HttpRequest, *, received_at: datetime | None = None
) -> tuple[dict, str]:
    """Verify the HTTP signature of a delivery, and return its signer's actor and ``keyId``.

    Out of band only — this fetches the signer's key when it is not held. The
    ``Date`` is weighed against ``received_at`` when given: a delivery that
    waited in our queue was not late when it arrived.
    """
    sig_header = request.headers.get("Signature")
    if not sig_header:
        raise HttpSignatureError("Missing Signature header")
    params = parse_signature_header(sig_header)
    key_id = params.get("keyId")
    headers_list = params.get("headers", "date").lower().split()
    signature_b64 = params.get("signature")
    if not key_id or not signature_b64:
        raise HttpSignatureError("Invalid Signature header")
    if not SIGNED_POST_HEADERS <= set(headers_list):
        raise HttpSignatureError("Signature leaves the request, its digest or its date out")
    try:
        signature = base64.b64decode(signature_b64, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise HttpSignatureError("Invalid signature encoding") from exc
    candidates = _signed_string_candidates(request, headers_list)

    try:
        actor_data, from_cache = _signing_actor(key_id)
    except HttpSignatureError as exc:
        actor_data = _held_for_the_gone(key_id) if exc.status in (404, 410) else None
        if actor_data is None:
            raise
        from_cache = False
    if not _key_signed(actor_data, signature, candidates):
        # A key rotated since we cached it fails exactly like a forgery does.
        # Give the peer's current one a chance before calling it one.
        if not from_cache:
            raise HttpSignatureError("Bad signature")
        actor_data, _ = _signing_actor(key_id, refresh=True)
        if not _key_signed(actor_data, signature, candidates):
            raise HttpSignatureError("Bad signature")
        log_evt("signature.key.rotated", remote_actor=actor_data.get("id"), key_id=key_id)

    digest_header = request.headers.get("Digest")
    if not digest_header:
        raise HttpSignatureError("Missing Digest header")
    body_digest = base64.b64encode(hashlib.sha256(request.body).digest()).decode()
    if digest_header != f"SHA-256={body_digest}":
        raise HttpSignatureError("Bad digest")

    check_signature_date(request.headers.get("Date"), now=received_at)
    return actor_data, key_id


def _signing_actor(key_id: str, *, refresh: bool = False) -> tuple[dict, bool]:
    """Return the actor that publishes ``key_id``, and whether it came from the cache.

    The key is read where its id says it lives and has to be filed under its
    owner's address; read anywhere but at that address, it also has to call itself
    by that id. A document may only answer for the address it was fetched from —
    anyone can serve their own key under somebody else's ``id`` — so where the key
    was read from decides whose it is. A server that publishes its keys apart from
    its actors (``…/users/bob/main-key``) answers there for an actor it names,
    whose own document then has to carry the same key.
    """
    key_url = key_id.split("#", 1)[0]
    document, from_cache = cached_actor(key_url, refresh=refresh)
    owner = document.get("id")
    key = document.get("publicKey")
    if not isinstance(owner, str) or not isinstance(key, dict):
        raise HttpSignatureError("No public key")
    if not isinstance(key.get("publicKeyPem"), str) or not key["publicKeyPem"]:
        raise HttpSignatureError("No public key")
    # Read at its owner's own address, where it was read says whose it is, however
    # the key calls itself — servers name it without the fragment, or not at all.
    # Published apart from its owner, it has to answer to the id it was asked by.
    at_home = same_actor(owner, key_url)
    names_it = at_home or key.get("id") == key_id
    if not (owner and files_under(key_id, owner) and names_it):
        log_evt("signature.actor.disowned", remote_actor=key_url, key_id=key_id, claimed=owner)
        raise HttpSignatureError(f"Key {key_id} answers for {owner}")
    claimed = key.get("owner")
    if isinstance(claimed, dict):
        claimed = claimed.get("id")
    if claimed is not None and not (isinstance(claimed, str) and same_actor(claimed, owner)):
        raise HttpSignatureError(f"Key {key_id} is said to belong to {claimed}")
    if at_home:
        return document, from_cache
    actor_data, actor_cached = cached_actor(owner, refresh=refresh)
    published = actor_data.get("publicKey")
    published = published.get("publicKeyPem") if isinstance(published, dict) else None
    if not same_actor(actor_data.get("id"), owner) or published != key["publicKeyPem"]:
        raise HttpSignatureError(f"Actor {owner} does not publish key {key_id}")
    return actor_data, from_cache and actor_cached


def _held_for_the_gone(key_id: str) -> dict | None:
    """Return the key held for an actor its server no longer serves, as its document had it.

    An account erased elsewhere says goodbye signed by a key its server has just
    stopped publishing: the copy kept here is what lets the goodbye be read.
    """
    held = FediRemoteKey.objects.filter(key_id=key_id).first()
    if held is None:
        return None
    return {
        "id": held.owner,
        "publicKey": {"id": key_id, "owner": held.owner, "publicKeyPem": held.public_key_pem},
    }


# How far a signed request's Date may stand from our clock, either way.
SIGNATURE_DATE_SKEW_S = 300


def check_signature_date(date_header: str | None, *, now: datetime | None = None) -> None:
    """Refuse a signed request dated too far from ``now``: it may be one replayed."""
    if not date_header:
        raise HttpSignatureError("Missing Date header")
    try:
        parsed_date = parsedate_to_datetime(date_header)
    except (TypeError, ValueError, OverflowError) as exc:
        raise HttpSignatureError("Invalid Date header") from exc
    if parsed_date is None:
        raise HttpSignatureError("Invalid Date header")
    if parsed_date.tzinfo is None:
        parsed_date = parsed_date.replace(tzinfo=UTC)
    if abs(((now or datetime.now(UTC)) - parsed_date).total_seconds()) > SIGNATURE_DATE_SKEW_S:
        raise HttpSignatureError("Date header out of range")


def build_signed_headers(
    actor, url: str, body: bytes, method: str = "post", *, query: bool = True
) -> tuple[dict, str]:
    """Build headers with HTTP signatures for an outgoing request.

    Parameters
    ----------
    actor: FediActor-like
        Local actor used to sign the request. Must expose ``actor_id`` and
        ``private_key_pem`` attributes.
    url: str
        Target URL of the request.
    body: bytes
        Raw request body. For ``GET`` requests this should be ``b""``.
    method: str, optional
        HTTP method used for the request. Defaults to ``"post"``.
    """
    parsed = urlparse(url)
    host = parsed.netloc
    path = parsed.path or "/"
    date = formatdate(timeval=None, localtime=False, usegmt=True)
    method = method.lower()
    key_id_actor = actor.actor_id
    if not (isinstance(key_id_actor, str) and key_id_actor.startswith(("http://", "https://"))):
        key_id_actor = absolute_url(reverse("actor", args=[actor.user.username]))
    if method == "get":
        # A GET has no body to bind, and says where it is going and when: that,
        # query included, is what a reader checks — and only that, so the
        # ``Accept`` the caller chose is left as it chose it.
        target = f"{path}?{parsed.query}" if parsed.query and query else path
        signed_string = f"(request-target): get {target}\nhost: {host}\ndate: {date}"
        signature = _sign(actor, signed_string)
        headers = {
            "Host": host,
            "Date": date,
            "Signature": (
                f'keyId="{key_id_actor}#main-key",algorithm="rsa-sha256",'
                f'headers="(request-target) host date",signature="{signature}"'
            ),
            "User-Agent": settings.ACTIVITYPUB_USER_AGENT,
        }
        return headers, signed_string
    digest = base64.b64encode(hashlib.sha256(body).digest()).decode()
    signed_string = (
        f"(request-target): {method} {path}\n"
        f"host: {host}\n"
        f"date: {date}\n"
        f"digest: SHA-256={digest}\n"
        f"content-type: {AP_MEDIA_TYPE}"
    )
    signature = _sign(actor, signed_string)
    headers = {
        "Host": host,
        "Date": date,
        "Digest": f"SHA-256={digest}",
        "Signature": (
            f'keyId="{key_id_actor}#main-key",algorithm="rsa-sha256",'
            f'headers="(request-target) host date digest content-type",signature="{signature}"'
        ),
        "Content-Type": AP_MEDIA_TYPE,
        "Accept": AP_ACCEPT,
        "User-Agent": settings.ACTIVITYPUB_USER_AGENT,
    }
    return headers, signed_string


def _sign(actor, signed_string: str) -> str:
    """Return ``signed_string`` signed with ``actor``'s private key, base64-encoded."""
    private_key = load_pem_private_key(actor.private_key_pem.encode(), password=None)
    return base64.b64encode(
        private_key.sign(signed_string.encode(), padding.PKCS1v15(), hashes.SHA256())
    ).decode()


# How long a peer has to take a delivery and say how it went, and how much of what
# it says is kept. A timeout bounds each read from the socket, not the exchange.
DELIVERY_TIMEOUT_S = 10
DELIVERY_SECONDS = DELIVERY_TIMEOUT_S + FETCH_BODY_SECONDS
REFUSAL_MAX_BYTES = 2048
REFUSAL_SECONDS = 5.0


@dataclass(frozen=True)
class DeliveryAnswer:
    """How a peer answered a delivery, and no more of it than is ever read.

    ``text`` says why it refused, in a bounded piece; a peer's answer to a delivery
    it took is nobody's business here, so that one is never read at all.
    """

    status_code: int
    text: str = ""


def _refusal(response) -> str:
    """Return the start of what a peer said refusing a delivery, in what a column stores."""
    try:
        said = read_capped(response, REFUSAL_MAX_BYTES, seconds=REFUSAL_SECONDS)
    except (requests.RequestException, OSError):
        # The status arrived, and it is what the delivery is judged on.
        return ""
    return said[:REFUSAL_MAX_BYTES].decode("utf-8", "replace").replace("\x00", "")


def _dialled_post(url: str, *, body: bytes, headers: dict) -> DeliveryAnswer:
    """POST ``body`` to an address ``url`` has been checked at, following nothing.

    The delivery door, and the only one of these that writes: what goes through
    it is signed, and a signature is made for one host and one path. So a
    redirect is not followed — a peer answering "put it over there" is asking for
    this server's signed request to be replayed at an address of its choosing,
    and a delivery that does not land is a delivery that will be tried again
    anyway.

    An inbox comes out of a peer's own actor document, which is exactly the kind
    of address that should never be dialled by name.

    Anyone whose server signs a Follow gets answered through here, so what comes
    back is streamed and the exchange bounded as a whole: read whole, a small
    compressed answer inflates until the worker is killed, and the message
    goes back on the queue to kill the next one.
    """
    addresses = checked_addresses(url)
    if not addresses:
        raise requests.exceptions.InvalidURL(f"Refusing to deliver to {url}")
    response = dialling.request(
        "POST",
        url,
        addresses=addresses,
        data=body,
        headers=headers,
        timeout=DELIVERY_TIMEOUT_S,
        within=DELIVERY_SECONDS,
        allow_redirects=False,
        stream=True,
    )
    try:
        status = response.status_code
        return DeliveryAnswer(status, "" if 200 <= status < 300 else _refusal(response))
    finally:
        response.close()


def wire_body(activity: dict) -> bytes:
    """Return the bytes an activity is delivered as.

    Shared with what measures an activity before storing it, so the measure
    can never drift from what is sent.
    """
    return json.dumps(activity).encode()


def ap_time(moment: datetime) -> str:
    """Return a moment as a list activity writes it, always to the microsecond.

    A bare ``isoformat()`` drops the fraction when the microsecond is zero, and
    the size a list's post is measured at relies on every date having one width.
    """
    return moment.isoformat(timespec="microseconds")


def _name_unknown(url: str) -> bool:
    """Whether ``url``'s host is an https server's name that resolves to nothing."""
    try:
        parsed = urlparse(url)
        host = parsed.hostname
    except ValueError:
        return False
    if parsed.scheme != "https" or not host:
        return False
    try:
        return not socket.getaddrinfo(host, parsed.port or 443, proto=socket.IPPROTO_TCP)
    except socket.gaierror:
        return True
    except (UnicodeError, ValueError):
        return False


class DeliveryPaused(Exception):
    """A delivery to a server deliveries are stopped for (:mod:`fedi.services.servers`)."""


def _delivered(url: str, *, body: bytes, headers: dict) -> DeliveryAnswer:
    """POST a delivery, unless deliveries to its server are stopped, and count how it went.

    An address refused before anything is dialled — a suspended server, a
    private one — says nothing about whether that server answers, and is not
    counted; a name that no longer resolves is the commonest way a server dies,
    and is.
    """
    from fedi.services.servers import delivery_answered, delivery_paused

    if delivery_paused(url):
        raise DeliveryPaused(url)
    try:
        resp = _dialled_post(url, body=body, headers=headers)
    except requests.exceptions.InvalidURL:
        if _name_unknown(url):
            delivery_answered(url, None)
        raise
    except requests.RequestException:
        delivery_answered(url, None)
        raise
    delivery_answered(url, resp.status_code)
    return resp


def post_activity(actor, url: str, activity: dict):
    """Send ``activity`` to ``url`` signed as ``actor``.

    Returns the :class:`DeliveryAnswer`, or ``None`` when no answer came.
    """
    body = wire_body(activity)
    headers, _ = build_signed_headers(actor, url, body)
    logger = logging.getLogger("fedi.http")
    logger.debug(
        "Outgoing POST",
        extra={
            "target_url": url,
            "body": body.decode(),
            "headers": headers,
        },
    )
    parsed = urlparse(url)
    start = time.monotonic()
    error_class = error_msg = None
    try:
        resp = _delivered(url, body=body, headers=headers)
        status = resp.status_code
    except Exception as exc:  # pragma: no cover - network errors
        resp = None
        status = None
        error_class = exc.__class__.__name__
        error_msg = str(exc)
    elapsed_ms = int((time.monotonic() - start) * 1000)
    log_evt(
        "http.post",
        logger=logger,
        target_host=parsed.netloc,
        target_url=url,
        http_status=status,
        elapsed_ms=elapsed_ms,
        key_id=f"{actor.actor_id}#main-key",
        error_class=error_class,
        error_msg=error_msg,
    )
    return resp


def post_as_it_was_signed(url: str, body: bytes, headers: dict):
    """POST bytes that were signed earlier, exactly as they were signed.

    The counterpart to :func:`post_activity` for the one activity that cannot be
    signed at the moment it is sent: a farewell, whose key went with the account
    it is about. Neither the body nor the headers may be touched here — the
    digest in the headers is of these bytes, and the signature is of that digest.
    """
    logger = logging.getLogger("fedi.http")
    parsed = urlparse(url)
    start = time.monotonic()
    error_class = error_msg = None
    try:
        resp = _delivered(url, body=body, headers=headers)
        status = resp.status_code
    except Exception as exc:  # pragma: no cover - network errors
        resp = None
        status = None
        error_class = exc.__class__.__name__
        error_msg = str(exc)
    log_evt(
        "http.post",
        logger=logger,
        target_host=parsed.netloc,
        target_url=url,
        http_status=status,
        elapsed_ms=int((time.monotonic() - start) * 1000),
        error_class=error_class,
        error_msg=error_msg,
    )
    return resp


# --- Activity publishing helpers -------------------------------------------------


def _activity_id() -> str:
    return absolute_url(reverse("activity", args=[uuid.uuid4()]))


def ap_actor(actor) -> str:
    """Return the actor's IRI, for use as an activity's ``actor`` value.

    An activity references its actor **by IRI**, never as an embedded object.
    Mastodon tolerates an embedded ``{"id": ...}`` (it funnels the field
    through a ``value_or_id`` helper), but Takahe-based servers — NeoDB among
    them — pass ``document["actor"]`` straight into ``urlparse()`` and a
    ``objects.get(actor_uri=...)`` lookup; a dict there raises ``AttributeError``
    and the whole inbox POST answers ``500``. So keep this a bare string that
    every peer can read. The avatar and the rest live on the actor document
    (see the ``actor`` view), which consumers dereference from this IRI.
    """
    return actor.actor_id


def ensure_addressing(actor, payload: dict, visibility: str = "public") -> dict:
    """Complète ``to``/``cc`` selon la visibilité et la spec."""
    payload.setdefault("@context", AP_CONTEXT)
    payload.setdefault("actor", ap_actor(actor))
    if visibility == "public":
        to = set(payload.get("to", []))
        cc = set(payload.get("cc", []))
        to.add(AS_PUBLIC)
        cc.add(actor.followers_url)
        payload["to"] = list(to)
        payload["cc"] = list(cc)
    elif visibility == "followers":
        to = set(payload.get("to", []))
        to.add(actor.followers_url)
        payload["to"] = list(to)
    return payload


def save_activity(actor, type_: str, payload: dict, visibility: str = "public") -> FediActivity:
    """Persist une activité ActivityStreams avec ap_id dereférençable."""
    ap_id = _activity_id()
    payload = dict(payload)
    payload.setdefault("id", ap_id)
    payload.setdefault("type", type_)
    payload = ensure_addressing(actor, payload, visibility=visibility)
    rec = FediActivity.objects.create(
        actor=actor, ap_id=ap_id, type=type_, payload=payload, visibility=visibility
    )
    log_evt("activity.create", ap_id=ap_id, type=type_, visibility=visibility)
    return rec


# What an activity says when it takes something back rather than announces it.
# A record written by an import is delivered to nobody, but it is served: it sits
# in the member's outbox, and a peer that walks one holds a copy of it. These are
# the only words that can ever tell that peer the thing is gone, so they go out
# whatever wrote what they name.
WITHDRAWALS = frozenset({"Delete", "Remove", "Undo"})


def enqueue_fanout(activity: FediActivity) -> int:
    """Write one ``FediDelivery`` per ``ACCEPTED`` follower, and start the sending."""
    # A note written by an import is a record, not an announcement, and a decade
    # of viewings delivered at once would flood every follower's feed. The guard
    # sits here, at the one place they all pass through, rather than at each of
    # the callers that decide whether to publish. See :mod:`fedi.backfill`.
    #
    # A withdrawal is not an announcement and is never held back by it: held
    # back, an imported entry taken back would leave its note standing for ever
    # on every server that had read the outbox.
    if activity.backfilled and activity.type not in WITHDRAWALS:
        return 0
    # A post that has been taken down is never sent again. A withdrawal rewrites
    # the row it withdraws — the Delete wears the ``deleted_at`` of the note it
    # replaces — so this reads the verb and not the column alone, or nothing
    # would ever be withdrawn at all. What it stops is a later pass over the
    # table putting a note back on the wire months after its author took it
    # back, which is how a note deleted on a Sunday was republished to every
    # follower on the Wednesday, and stood on the mirror for good.
    if activity.deleted_at and activity.type not in WITHDRAWALS:
        return 0
    # A post for the accounts it names goes to them and to no follower: the
    # caller that named them is the one that reaches them. An entry names nobody,
    # so one kept to its author goes nowhere at all.
    if activity.visibility == Visibility.DIRECT:
        return 0
    followers = activity.actor.followers.filter(state=FediFollower.ACCEPTED)
    # A send that landed is ``sent``, and a worker still running code older
    # than ``FediReach`` wrote only that: counted before the reset below, or the
    # follower holding the post would get this edit as a Create and drop it.
    landed = {
        server_of(remote_actor_id)
        for remote_actor_id in activity.deliveries.filter(status=FediDelivery.SENT).values_list(
            "follower__remote_actor_id", flat=True
        )
    }
    FediReach.objects.bulk_create(
        [
            FediReach(activity=activity, server=server)
            for server in landed - set(activity.reaches.values_list("server", flat=True))
        ],
        ignore_conflicts=True,
    )
    created = 0
    log_evt("fanout.start", ap_id=activity.ap_id, followers=followers.count())
    local_domain = urlparse(settings.ACTIVITYPUB_DOMAIN).hostname
    for f in followers:
        if urlparse(f.remote_actor_id).hostname == local_domain:
            try:
                from .tasks import deliver_activity_locally

                deliver_activity_locally(activity.id, f.id)
            except Exception as exc:  # pragma: no cover - delivery errors
                log_evt("fanout.enqueue.error", follower_id=f.id, error=str(exc))
        else:
            # An edit fans its activity out again, and the row for the pair is
            # already there. It is reset rather than joined by a twin: its status
            # says how the latest send went, and the send about to happen is what
            # answers that now. Whether it ever landed is kept apart, in
            # ``FediReach``.
            delivery, _ = FediDelivery.objects.update_or_create(
                activity=activity,
                follower=f,
                defaults={
                    "status": FediDelivery.QUEUED,
                    "retry_count": 0,
                    "next_backoff_s": None,
                    "last_error": "",
                },
            )
            try:
                from .tasks import deliver_activity

                # Named outright, because an activity that has been rewritten
                # has a row per fanout and only this one is about this send.
                deliver_activity.delay(activity.id, f.id, delivery.id)
            except Exception as exc:  # pragma: no cover - delivery errors
                log_evt("fanout.enqueue.error", follower_id=f.id, error=str(exc))
            created += 1
    log_evt("fanout.done", deliveries=created)
    return created
