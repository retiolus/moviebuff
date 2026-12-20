import base64
import binascii
import hashlib
import hmac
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
from datetime import UTC, datetime, timedelta
from email.utils import formatdate, parsedate_to_datetime
from functools import partial
from typing import NamedTuple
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
from django.contrib.auth.base_user import AbstractBaseUser
from django.core.cache import cache
from django.core.exceptions import ImproperlyConfigured
from django.db import IntegrityError, transaction
from django.http import HttpRequest
from django.urls import reverse
from django.utils.dateparse import parse_datetime
from django.utils.http import parse_header_parameters

from moviebuff import dialling
from moviebuff.logs import log_evt
from moviebuff.version import user_agent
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
    FediRemoteActor,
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

# What we ask peers for: both spellings ActivityPub §3.2 equates, with **no parameters**.
# NeoDB matches it against exact strings: ``profile=`` or ``q=`` gets a web page, not the entry.
AP_ACCEPT = "application/activity+json, application/ld+json"

# The namespace of this server's own terms; one spelling on every instance.
MOVIEBUFF_NS = "https://moviebuff.social/ns#"

# The one context every document carries: a peer normalizing to JSON-LD drops undefined properties,
# which would drop the whole entry. Declaring an unused term costs a line.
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
        "startTimePrecision": "moviebuff:startTimePrecision",
        # Mastodon's terms, missing from the ActivityStreams context.
        "sensitive": "as:sensitive",
        "Hashtag": "as:Hashtag",
        # The entry's pieces, in a catalogue's words; declared here so a reader that expands the
        # document keeps them.
        "relatedWith": "moviebuff:relatedWith",
        "withRegardTo": "moviebuff:withRegardTo",
        "status": "moviebuff:status",
        "value": "moviebuff:value",
        "best": "moviebuff:best",
        "worst": "moviebuff:worst",
        "Shelf": "moviebuff:Shelf",
        "ShelfItem": "moviebuff:ShelfItem",
        "commentText": "moviebuff:commentText",
        "recap": "moviebuff:recap",
        "year": "moviebuff:year",
    },
]


def same_actor(one: str | None, other: str | None) -> bool:
    """Return whether two actor ids name the same actor.

    Compared as written, bar a trailing slash: an actor id is an opaque address.
    """
    if not one or not other:
        return False
    return one.rstrip("/") == other.rstrip("/")


def files_under(key_id: str, owner: str) -> bool:
    """Whether ``key_id`` is filed under the address of ``owner``.

    A fragment of it (``…/bob#main-key``) or a path below it; anywhere else could be anybody's.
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
    """Return an absolute HTTPS URL for ``path`` using ``ACTIVITYPUB_DOMAIN`` (AS2 §3.1 wants
    absolute IRIs).
    """
    parsed = urlparse(settings.ACTIVITYPUB_DOMAIN)
    if parsed.scheme != "https" or not parsed.netloc:
        raise ImproperlyConfigured("ACTIVITYPUB_DOMAIN must be an https URL")
    origin = urlunparse(("https", parsed.netloc, "", "", "", ""))
    if not path.startswith("/"):
        path = "/" + path
    return f"{origin}{path}"


# PostgreSQL stores a moment past 9999 that no Python datetime reads back; every page drawing it
# would fail.
STORABLE_YEARS = (1900, 9998)


# What no column can hold: a NUL, and a lone UTF-16 surrogate, which JSON can spell and UTF-8
# cannot.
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

    A moment with no offset is read as UTC; an impossible one (``2026-02-30``) is no moment.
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
    """Normalize ActivityPub IDs for comparison: lowercase host, trailing slash stripped,
    scheme kept.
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

    A note comes back on every page holding it: whatever raises here costs that step on that note.
    """
    try:
        yield
    except Exception:
        logger.exception("Could not read the post %.200r", _minted(note))


def read_each_note(read: Callable[[list], dict], notes: Iterable) -> dict:
    """Read a page of notes at once, and failing that one by one, losing only what raises."""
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
    """Check whether two URLs share the same host and path, ignoring scheme, port and trailing
    slash.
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

    A signature says who sent an activity, not whose post it carries; Mastodon refuses it too.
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


def ensure_note_collections(activity: FediActivity) -> bool:
    r"""Add the ``likes`` and ``shares`` a Note lacks (ActivityPub §5.7, §5.8); say if any."""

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
    """Return a local :class:`Movie` by ``tmdb_id`` or ``imdb_id``, creating it if necessary."""
    qs = Movie.objects.all()
    movie = None
    if tmdb_id is not None:
        movie = qs.filter(tmdb_id=tmdb_id).first()
    if movie is None and imdb_id:
        movie = qs.filter(imdb_id=imdb_id).first()
    if movie is None:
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

    Losing the insert race on the unique ``tmdb_id`` is normal; the savepoint keeps the transaction.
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

    Case-insensitive: older MovieBuff servers advertise ``MovieBuff``.
    """
    name = data.get("software", {}).get("name")
    return isinstance(name, str) and name.lower() == "moviebuff"


def advertises_catalogue(data: dict) -> bool:
    """Return ``True`` if a NodeInfo document says the server keeps a catalogue.

    ``neodb`` in ``protocols`` is the token a film and TV catalogue advertises; ours carries it too.
    """
    protocols = data.get("protocols")
    return isinstance(protocols, list) and "neodb" in protocols


def _nodeinfo_href(links) -> str:
    """Return the newest NodeInfo document a server's discovery names.

    2.1 by preference, 2.0 when that is all there is (NeoDB offers only 2.0).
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


def _dialled_document(
    url: str, *, headers: dict, timeout: float, body_seconds: float | None = None
):
    """GET ``url`` at an address it has been checked at, and return the JSON it answers.

    Dials what was judged, not the name again (:mod:`moviebuff.dialling`); oversized raises.
    """
    body_seconds = FETCH_BODY_SECONDS if body_seconds is None else body_seconds
    addresses = checked_addresses(url)
    if not addresses:
        raise requests.exceptions.InvalidURL(f"Refusing to fetch {url}")
    response = dialling.get(
        url,
        addresses,
        headers=headers,
        timeout=timeout,
        within=timeout + body_seconds,
        stream=True,
    )
    try:
        response.raise_for_status()
        body = read_capped(response, FETCH_MAX_BYTES, seconds=body_seconds)
    finally:
        response.close()
    if len(body) > FETCH_MAX_BYTES:
        raise ValueError(f"{url} answered more than {FETCH_MAX_BYTES} bytes")
    return json.loads(body)


def nodeinfo_of_host(host: str, endpoint: str = "") -> dict:
    """Return a server's NodeInfo document, or an empty one when it has none.

    Kept whole: one fetch answers several questions about the peer.
    """
    cache_key = f"fedi:nodeinfo:{host}"
    cached = cache.get(cache_key)
    if cached is not None:
        return cached

    headers = {
        "Accept": "application/json",
        "User-Agent": user_agent(),
    }
    document = {}
    try:
        if not endpoint:
            well_known = f"https://{host}/.well-known/nodeinfo"
            found = _dialled_document(well_known, headers=headers, timeout=3)
            endpoint = _nodeinfo_href(found.get("links") if isinstance(found, dict) else None)
        if endpoint:
            # The second hop is an address the peer wrote: checked on its own terms (scheme and
            # every resolved address).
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


# A visitor waits on this read: each of its two hops gets this to answer and as long for its body.
SOFTWARE_READ_SECONDS = 1.0
SOFTWARE_KEPT_FOR = 24 * 3600


def software_named(host: str, *, may_ask: Callable[[], bool]) -> str:
    """Return what ``host``'s NodeInfo says it runs, or ``""``; asked only when ``may_ask()``.

    Read on that host alone, kept a day, a silence too; nothing of it is written down here.
    """
    key = f"fedi:software:{host}"
    known = cache.get(key)
    if known is not None or not may_ask():
        return known or ""
    name = ""
    headers = {"Accept": "application/json", "User-Agent": user_agent()}
    quick = {"timeout": SOFTWARE_READ_SECONDS, "body_seconds": SOFTWARE_READ_SECONDS}
    try:
        found = _dialled_document(f"https://{host}/.well-known/nodeinfo", headers=headers, **quick)
        href = _nodeinfo_href(found.get("links") if isinstance(found, dict) else None)
        if href and server_of(href) == host:
            document = _dialled_document(href, headers=headers, **quick)
            software = document.get("software") if isinstance(document, dict) else None
            named = software.get("name") if isinstance(software, dict) else None
            name = named[:64] if isinstance(named, str) else ""
    except (requests.RequestException, ValueError, KeyError, RecursionError):
        name = ""
    cache.set(key, name, SOFTWARE_KEPT_FOR)
    return name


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

    ``status`` is what the peer answered, if it did; ``temporary`` when asking later may succeed.
    """

    def __init__(self, *args, status: int | None = None, temporary: bool = False):
        super().__init__(*args)
        self.status = status
        self.temporary = temporary

    @property
    def whole_server(self) -> bool:
        """Whether the failure is the server's as a whole: no answer, ``429`` or ``502`` and up."""
        return self.temporary and (self.status is None or _says_leave_the_server_alone(self.status))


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

    Signed by default: GoToSocial and Mastodon authorized fetch read an unsigned GET as nobody.
    """
    headers = dict(headers or {})
    signing = signed and settings.FEDI_SIGNED_FETCH_ENABLED
    if signing:
        signer = signer or FediInstanceActor.current()
        headers.update(build_signed_headers(signer, url, b"", method="get")[0])
    response = _plain_get(url, headers, timeout, addresses, within, **kwargs)
    # Some servers verify the signature against the path alone, query left off.
    if signing and response.status_code == 401 and urlparse(url).query:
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


# A payload address can name this host's own network, so what a fetch may reach and bring back is
# bounded.
FETCH_TIMEOUT_S = 5.0
FETCH_MAX_BYTES = 256 * 1024
# A timeout bounds each socket read, not the body: a byte-at-a-time peer would hold a worker.
FETCH_BODY_SECONDS = 20.0


def read_capped(response, limit: int, *, seconds: float) -> bytes:
    """Return the decoded body of a streamed ``response``, up to ``limit + 1`` bytes.

    Decoded as it arrives, so a small compressed body is never inflated past the limit.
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
    except urllib3.exceptions.ReadTimeoutError as exc:
        raise requests.Timeout(str(exc)) from exc
    except urllib3.exceptions.ProtocolError as exc:
        raise requests.ConnectionError(str(exc)) from exc
    except urllib3.exceptions.HTTPError as exc:
        raise requests.RequestException(str(exc)) from exc
    return bytes(body)


# Fetched on the critical path of verifying an inbound signature, so it keeps a longer patience.
ACTOR_FETCH_TIMEOUT_S = 10.0

# Keys change about never; uncached, a boost makes hundreds of peers each hold a worker dialling
# out.
ACTOR_CACHE_TTL_S = getattr(settings, "FEDI_ACTOR_CACHE_TTL", 3600)

# Django servers (NeoDB, Takahē) redirect an address written without the slash: refusing costs us
# all of them. The chain is walked, and bounded so a peer cannot decide how long we wait.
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

    Walked here as ``requests`` would not re-check each hop; ``across_hosts`` is for WebFinger.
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
        # Read as latin-1 and written as UTF-8, as `requests` does: `http.client` decodes headers
        # the wrong way round.
        location = response.headers.get("Location") or ""
        location = location.encode("latin1", "ignore").decode("utf8", "ignore")
        response.close()
        try:
            moved_to = urljoin(url, location)
        except ValueError as exc:
            raise requests.exceptions.InvalidURL(f"Unreadable redirect from {url}") from exc
        if urlparse(moved_to).hostname != stayed_with:
            # Who somebody is may be claimed only by the host their address names.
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

    Every resolved address must be public; the caller dials these, not the name.
    """
    if "\\" in url:
        # requests ends the host at a backslash and urlparse does not: the host checked would not be
        # the host dialled.
        return []
    try:
        parsed = urlparse(url)
        host, port = parsed.hostname, parsed.port
    except ValueError:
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


_ANSWERED_AFTER_ALL = (requests.TooManyRedirects, requests.exceptions.InvalidURL)


class PeerUnavailable(Exception):
    """A server could not say what stands at an address: down, failing, or slowing us.

    Not an answer about the address, so the question stays open.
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

    Any 5xx, not only the standard ones: proxies use their own (Cloudflare 520 to 530).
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

    ``raise_unavailable`` raises :class:`PeerUnavailable` on a failure that says nothing of it.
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
        "User-Agent": user_agent(),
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
        # Streamed: left open, the connection is not returned to the pool and a busy worker runs out
        # of sockets.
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

    A JSON-LD profile is a space-separated list; ActivityStreams only has to be among them.
    """
    media_type, params = parse_header_parameters(value)
    if media_type == "application/activity+json":
        return True
    return media_type == "application/ld+json" and AS_NAMESPACE in params.get("profile", "").split()


def wants_activitypub(request) -> bool:
    """Return whether the client asked for the ActivityStreams representation (ActivityPub §3.2)."""
    accept = request.META.get("HTTP_ACCEPT", "")
    return any(is_activitypub_media_type(media_range) for media_range in accept.split(","))


def webfinger_document(host: str, resource: str, *, timeout: float = 10.0) -> tuple[int, dict]:
    """Ask ``host`` about ``resource`` and return ``(status, document)``.

    Dialled at checked addresses, as a member types the name; a redirect may leave the host.
    """
    url = f"https://{host}/.well-known/webfinger?{urlencode({'resource': resource})}"
    addresses = checked_addresses(url)
    if not addresses:
        raise requests.exceptions.InvalidURL(f"Refusing to ask {host} about {resource}")
    headers = {
        "Accept": "application/jrd+json",
        "User-Agent": user_agent(),
    }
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


# What an account can call itself (ActivityStreams 2.0 Vocabulary §2, Actor Types).
ACTOR_TYPES = frozenset({"Person", "Service", "Group", "Organization", "Application"})


def is_actor_type(kind: object) -> bool:
    """Return whether an object's ``type`` makes it an actor; a JSON-LD list naming one counts."""
    kinds = kind if isinstance(kind, list) else [kind]
    return any(isinstance(each, str) and each in ACTOR_TYPES for each in kinds)


def fetch_actor(actor_id: str) -> dict:
    """Fetch a remote actor and return its JSON data.

    Must be served as ActivityStreams and be an actor: an uploaded JSON file would sign as the host.
    """
    if HOST_BUDGET.is_held(authority_of(actor_id)):
        raise HttpSignatureError(f"{actor_id} is not asked for now", temporary=True)
    try:
        addresses = checked_addresses(actor_id, raise_unavailable=True)
    except PeerUnavailable as exc:
        raise HttpSignatureError(f"No answer for actor {actor_id}", temporary=True) from exc
    if not addresses:
        log_evt("actor.fetch.refused", remote_actor=actor_id, target_url=actor_id)
        raise HttpSignatureError(f"Refusing to fetch actor {actor_id}")
    headers = {
        "Accept": AP_ACCEPT,
        "User-Agent": user_agent(),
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
        # A streamed answer holds its connection until closed (see `fetch_ap_object`).
        try:
            status = response.status_code
            response.raise_for_status()
            # `raise_for_status` lets a 3xx through: this is a chain that ran past its bound.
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
        failure = HttpSignatureError(msg, status=status, temporary=_may_answer_later(exc, status))
        # The address is a stranger's header: only what speaks for the whole server holds it.
        if failure.whole_server:
            HOST_BUDGET.hold(
                authority_of(actor_id), asked=_seconds_asked_for(exc.response) if status else 0
            )
        raise failure from exc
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


def _may_answer_later(exc: Exception, status: int | None) -> bool:
    """Whether a failed fetch is the server's state for now, as Mastodon retries a delivery."""
    if status is None:
        # A body cut in mid-transfer is the line dropping, not an answer.
        cut = (requests.ConnectionError, requests.Timeout, requests.exceptions.ChunkedEncodingError)
        return isinstance(exc, cut) or (
            isinstance(exc, OSError) and not isinstance(exc, requests.RequestException)
        )
    from fedi.services.servers import refused_for_good

    return status >= 400 and not refused_for_good(status)


def sanitize_remote_html(html) -> str:
    """Return remote HTML reduced to the allowlist. Remote markup is user input."""
    kept = markup_within_reach(html if isinstance(html, str) else "")
    if not holds_too_much_in_tags(kept):
        drawn = bleach.clean(kept, tags=REMOTE_ALLOWED_TAGS, attributes=REMOTE_ALLOWED_ATTRS)
        if len(drawn) <= PEER_MARKUP_MOST_DRAWN:
            return drawn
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
    """Drop the cached copy of a peer's actor document, when the peer says it changed."""
    cache.delete(_actor_cache_key(actor_id))


def cached_actor(actor_id: str, *, refresh: bool = False) -> tuple[dict, bool]:
    """Return a peer's actor document, and whether it came from the cache.

    Only fetched documents are cached, so a briefly unreachable peer is not written off for an hour.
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

    Ours, whatever the request says: a signature made for another server must not be good here.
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
    params: dict,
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
        elif header in TIME_PARAMETERS:
            value = params.get(TIME_PARAMETERS[header], "")
            if not value:
                raise HttpSignatureError(f"Missing parameter for {header}")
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


def _signed_string_candidates(request, headers_list, params) -> list[str]:
    """Return the strings the peer may have signed, the likeliest first.

    Some servers sign ``Content-Type`` without the charset; both readings are tried.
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
        signed_string(request, headers_list, content_type=kind, host=host, params=params)
        for host in signed_host_spellings()
        for kind in content_types
    ]


# Past this, checking costs more than a request is worth; no server mints one.
MAX_KEY_BITS = 4096


def _key_signed(actor_data: dict, signature: bytes, candidates: list[str]) -> bool:
    """Return whether the actor's published key signed any of ``candidates``."""
    pem = (actor_data.get("publicKey") or {}).get("publicKeyPem")
    return key_signed(pem, signature, candidates)


def key_signed(pem: str | None, signature: bytes, candidates: list[str]) -> bool:
    """Return whether the RSA key in ``pem`` signed any of ``candidates``.

    RSA with SHA-256 is all the Fediverse signs with; any other key signed nothing.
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


# Algorithms read as RSA with SHA-256, the one key the Fediverse signs with; ``hs2019`` by default.
SIGNATURE_ALGORITHMS = ("rsa-sha256", "hs2019")
# The pseudo-headers that sign a parameter of the signature itself, ``hs2019`` only.
TIME_PARAMETERS = {"(created)": "created", "(expires)": "expires"}


class SignedRequest(NamedTuple):
    """What a request's signature claims, checked as far as it can be without the key."""

    key_id: str
    signature: bytes
    candidates: list[str]


def signature_parameters(header: str) -> tuple[dict, list[str]]:
    """Return a ``Signature`` header's parameters and the headers it covers, as Mastodon reads them.

    Any algorithm but RSA with SHA-256 is refused.
    """
    params = parse_signature_header(header)
    algorithm = params.get("algorithm", "hs2019").lower()
    if algorithm not in SIGNATURE_ALGORITHMS:
        raise HttpSignatureError(f"Unsupported signature algorithm {algorithm}")
    default = "(created)" if algorithm == "hs2019" else "date"
    covered = params.get("headers", default).lower().split()
    if algorithm != "hs2019" and set(TIME_PARAMETERS) & set(covered):
        raise HttpSignatureError("(created) and (expires) are signed with hs2019 only")
    if not ({"date", "(created)"} & set(covered)):
        raise HttpSignatureError("Signature leaves its date out")
    return params, covered


def checked_delivery(request, *, received_at: datetime | None = None) -> SignedRequest:
    """Check a delivery's signature for all but its key: what it covers, the digest, its time.

    ``received_at`` stands for now when given.
    """
    sig_header = request.headers.get("Signature")
    if not sig_header:
        raise HttpSignatureError("Missing Signature header")
    params, headers_list = signature_parameters(sig_header)
    key_id = params.get("keyId")
    signature_b64 = params.get("signature")
    if not key_id or not signature_b64:
        raise HttpSignatureError("Invalid Signature header")
    # As Mastodon: the request line may be left out of a POST whose digest is signed.
    if "digest" not in headers_list:
        raise HttpSignatureError("Signature leaves the digest out")
    try:
        signature = base64.b64decode(signature_b64, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise HttpSignatureError("Invalid signature encoding") from exc
    candidates = _signed_string_candidates(request, headers_list, params)
    check_digest(request.headers.get("Digest"), request.body)
    check_signature_time(params, headers_list, request.headers.get("Date"), now=received_at)
    return SignedRequest(key_id, signature, candidates)


def check_digest(header: str | None, body: bytes) -> None:
    """Refuse a body its ``Digest`` header does not describe, read as a list with SHA-256 in it."""
    if not header:
        raise HttpSignatureError("Missing Digest header")
    digests = {}
    for part in header.split(","):
        algorithm, _, value = part.partition("=")
        digests[algorithm.strip().lower()] = value.strip()
    if "sha-256" not in digests:
        raise HttpSignatureError("Digest without SHA-256")
    body_digest = base64.b64encode(hashlib.sha256(body).digest()).decode()
    if not hmac.compare_digest(digests["sha-256"].encode(), body_digest.encode()):
        raise HttpSignatureError("Bad digest")


def verify_http_signature(
    request: HttpRequest, *, received_at: datetime | None = None
) -> tuple[dict, str]:
    """Verify the HTTP signature of a delivery, and return its signer's actor and ``keyId``.

    Out of band only: it fetches the key. Its time is weighed against ``received_at`` when given.
    """
    key_id, signature, candidates = checked_delivery(request, received_at=received_at)

    try:
        actor_data, from_cache = signing_actor(key_id)
        unanswered = None
    except HttpSignatureError as exc:
        # As Mastodon: a server that cannot say its key now is checked against the key held.
        held = exc.temporary or exc.status in (404, 410)
        actor_data = _held_key(key_id) if held else None
        if actor_data is None:
            raise
        from_cache, unanswered = False, exc if exc.temporary else None
    if not _key_signed(actor_data, signature, candidates):
        # The key may have changed since it was held: asked again later, as Mastodon does.
        if unanswered is not None:
            raise HttpSignatureError(
                "Bad signature with the key held", status=unanswered.status, temporary=True
            )
        # A key rotated since cached fails like a forgery: give the current one a chance first.
        if not from_cache:
            raise HttpSignatureError("Bad signature")
        actor_data, _ = signing_actor(key_id, refresh=True)
        if not _key_signed(actor_data, signature, candidates):
            raise HttpSignatureError("Bad signature")
        log_evt("signature.key.rotated", remote_actor=actor_data.get("id"), key_id=key_id)
    return actor_data, key_id


def signing_actor(key_id: str, *, refresh: bool = False) -> tuple[dict, bool]:
    """Return the actor that publishes ``key_id``, and whether it came from the cache.

    A document answers only for the address it was fetched from: where the key was read decides.
    """
    key_url = key_id.split("#", 1)[0]
    document, from_cache = cached_actor(key_url, refresh=refresh)
    owner = document.get("id")
    key = document.get("publicKey")
    if not isinstance(owner, str) or not isinstance(key, dict):
        raise HttpSignatureError("No public key")
    if not isinstance(key.get("publicKeyPem"), str) or not key["publicKeyPem"]:
        raise HttpSignatureError("No public key")
    # Read at its owner's address, it is theirs however it calls itself; published apart, it must
    # answer to its asked id.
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


def _held_key(key_id: str) -> dict | None:
    """Return the key held under ``key_id`` as its owner's document had it, with the profile kept.

    For a server not answering, or an erased account's goodbye signed by a key just unpublished.
    """
    held = FediRemoteKey.objects.filter(key_id=key_id).first()
    if held is None:
        return None
    document = {
        "id": held.owner,
        "publicKey": {"id": key_id, "owner": held.owner, "publicKeyPem": held.public_key_pem},
    }
    known = FediRemoteActor.objects.filter(id__in=actor_spellings(held.owner)).first()
    if known is not None:
        profile = {
            "preferredUsername": known.username,
            "name": known.display_name,
            "url": known.profile_url,
            "icon": {"type": "Image", "url": known.avatar_url} if known.avatar_url else None,
        }
        document.update({field: value for field, value in profile.items() if value})
    return document


# Mastodon's: a signature lasts five minutes unless it says otherwise, half a day at most, and
# either end of that is read an hour loosely, for clocks that drift.
SIGNATURE_LIFETIME = timedelta(minutes=5)
SIGNATURE_LIFETIME_MAX = timedelta(hours=12)
CLOCK_SKEW = timedelta(hours=1)


def check_signature_time(
    params: dict, covered: list[str], date_header: str | None, *, now: datetime | None = None
) -> None:
    """Refuse a signature made too far ahead or past its time: it may be one replayed.

    Its time is ``(created)`` when signed, otherwise ``Date``.
    """
    if "(created)" in covered:
        created = _signed_instant(params.get("created"))
    else:
        created = _http_date(date_header)
    now = now or datetime.now(UTC)
    try:
        expires = created + SIGNATURE_LIFETIME
        if "(expires)" in covered:
            expires = _signed_instant(params.get("expires"))
        expires = min(expires, created + SIGNATURE_LIFETIME_MAX)
        in_time = created <= now + CLOCK_SKEW and now <= expires + CLOCK_SKEW
    except OverflowError as exc:
        raise HttpSignatureError("Signature out of its time") from exc
    if not in_time:
        raise HttpSignatureError("Signature out of its time")


def _signed_instant(value: str | None) -> datetime:
    """Read a ``created`` or ``expires`` parameter, seconds since the epoch."""
    try:
        return datetime.fromtimestamp(int(value or ""), tz=UTC)
    except (ValueError, OverflowError, OSError) as exc:
        raise HttpSignatureError("Invalid signature time") from exc


def _http_date(date_header: str | None) -> datetime:
    if not date_header:
        raise HttpSignatureError("Missing Date header")
    try:
        parsed_date = parsedate_to_datetime(date_header)
    except (TypeError, ValueError, OverflowError) as exc:
        raise HttpSignatureError("Invalid Date header") from exc
    if parsed_date is None:
        raise HttpSignatureError("Invalid Date header")
    return parsed_date if parsed_date.tzinfo else parsed_date.replace(tzinfo=UTC)


def build_signed_headers(
    actor, url: str, body: bytes, method: str = "post", *, query: bool = True
) -> tuple[dict, str]:
    """Build the signed headers of an outgoing request; ``body`` is ``b""`` for a ``GET``."""
    parsed = urlparse(url)
    host = parsed.netloc
    path = parsed.path or "/"
    date = formatdate(timeval=None, localtime=False, usegmt=True)
    method = method.lower()
    key_id_actor = actor.actor_id
    if not (isinstance(key_id_actor, str) and key_id_actor.startswith(("http://", "https://"))):
        key_id_actor = absolute_url(reverse("actor", args=[actor.user.username]))
    if method == "get":
        # A GET binds no body, only where and when (query included); the caller's ``Accept`` is left
        # alone.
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
            "User-Agent": user_agent(),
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
        "User-Agent": user_agent(),
    }
    return headers, signed_string


def _sign(actor, signed_string: str) -> str:
    """Return ``signed_string`` signed with ``actor``'s private key, base64-encoded."""
    private_key = load_pem_private_key(actor.private_key_pem.encode(), password=None)
    return base64.b64encode(
        private_key.sign(signed_string.encode(), padding.PKCS1v15(), hashes.SHA256())
    ).decode()


# How long a peer has to take a delivery and say how it went; a timeout bounds each read, not the
# exchange.
DELIVERY_TIMEOUT_S = 10
DELIVERY_SECONDS = DELIVERY_TIMEOUT_S + FETCH_BODY_SECONDS
REFUSAL_MAX_BYTES = 2048
REFUSAL_SECONDS = 5.0


@dataclass(frozen=True)
class DeliveryAnswer:
    """How a peer answered a delivery, and no more of it than is ever read.

    ``text`` says why it refused, bounded; the answer to an accepted delivery is never read.
    """

    status_code: int
    text: str = ""


def _refusal(response) -> str:
    """Return the start of what a peer said refusing a delivery, in what a column stores."""
    try:
        said = read_capped(response, REFUSAL_MAX_BYTES, seconds=REFUSAL_SECONDS)
    except (requests.RequestException, OSError):
        return ""
    return said[:REFUSAL_MAX_BYTES].decode("utf-8", "replace").replace("\x00", "")


def _dialled_post(url: str, *, body: bytes, headers: dict) -> DeliveryAnswer:
    """POST ``body`` to an address ``url`` has been checked at, following nothing.

    A redirect would replay a signed request at an address the peer chose.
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
    """Return the bytes an activity is delivered as; size checks measure these same bytes."""
    return json.dumps(activity).encode()


def ap_time(moment: datetime) -> str:
    """Return a moment as a list activity writes it, always to the microsecond.

    ``isoformat()`` drops a zero fraction, and a list post's measured size relies on one width.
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

    Refusals before dialling (suspended, private) are not counted; a name that stops resolving is.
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
    """Send ``activity`` to ``url`` signed as ``actor``; return the :class:`DeliveryAnswer`,
    or ``None``.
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

    For a farewell, whose key went with the account: touching body or headers breaks the digest.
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


def activity_address(activity_uuid: uuid.UUID | str) -> str:
    """Return the address an activity kept in its own row is served at."""
    return absolute_url(reverse("activity", args=[activity_uuid]))


def new_activity_id() -> str:
    """Mint the address of a new activity kept in its own row."""
    return activity_address(uuid.uuid4())


def note_address(note_uuid: uuid.UUID) -> str:
    """Return the address one of our notes is served at."""
    return absolute_url(reverse("note_object", args=[note_uuid]))


def fragment_id(actor, kind: str) -> str:
    """Mint the id of an activity kept in no row: a fragment of its actor's document, as Mastodon's.

    It resolves, to the actor, and is never reused.
    """
    return f"{actor.actor_id}#{kind}/{uuid.uuid4()}"


def update_id(note_id: str) -> str:
    """Mint the id of an ``Update`` of ``note_id``, as Mastodon does; its row keeps the Create's."""
    return f"{note_id}#updates/{uuid.uuid4()}"


def undo_id(actor, undone_id: str) -> str:
    """Return the id of ``actor``'s ``Undo`` of ``undone_id``: the same for every send of it."""
    return f"{actor.actor_id}#undo/{uuid.uuid5(uuid.NAMESPACE_URL, undone_id)}"


def ap_actor(actor) -> str:
    """Return the actor's IRI, for use as an activity's ``actor`` value.

    A bare string: Takahē-based servers (NeoDB) ``urlparse()`` it and answer ``500`` on a dict.
    """
    return actor.actor_id


def ensure_addressing(actor, payload: dict, visibility: str = "public") -> dict:
    """Fill in ``to``/``cc`` for ``visibility``."""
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
    """Store an activity under a fresh, dereferenceable ``ap_id``."""
    ap_id = new_activity_id()
    payload = dict(payload)
    payload.setdefault("id", ap_id)
    payload.setdefault("type", type_)
    payload = ensure_addressing(actor, payload, visibility=visibility)
    rec = FediActivity.objects.create(
        actor=actor, ap_id=ap_id, type=type_, payload=payload, visibility=visibility
    )
    log_evt("activity.create", ap_id=ap_id, type=type_, visibility=visibility)
    return rec


# What takes something back. An import's record is served in the outbox, so a peer that walked it
# holds a copy: only these can tell it the thing is gone, whatever wrote what they name.
WITHDRAWALS = frozenset({"Delete", "Remove", "Undo"})


def may_deliver(user: AbstractBaseUser) -> bool:
    """Whether what ``user`` does may leave this server at all."""
    profile = getattr(user, "userprofile", None)
    return bool(settings.ACTIVITYPUB_ENABLED and profile and profile.fedi_enabled)


class _OnceAfterCommit:
    """A commit hook that does nothing when an earlier one of the same commit and key ran."""

    def __init__(self, key: tuple, func: Callable[[], None], earlier: "list[_OnceAfterCommit]"):
        self.key = key
        self.func = func
        self.earlier = earlier
        self.ran = False

    def __call__(self) -> None:
        self.ran = True
        # One rolled back with its savepoint never runs, and leaves the send to this one.
        if not any(hook.ran for hook in self.earlier):
            self.func()


def once_after_commit(key: tuple, func: Callable[[], None]) -> None:
    """Run ``func`` once the transaction commits, unless an earlier ``key`` of it runs first."""
    earlier = [
        hook
        for _, hook, *_ in transaction.get_connection().run_on_commit
        if isinstance(hook, _OnceAfterCommit) and hook.key == key and not hook.ran
    ]
    transaction.on_commit(_OnceAfterCommit(key, func, earlier))


def fan_out_after_commit(activity: FediActivity) -> None:
    """Fan ``activity`` out once the transaction writing it commits; a rollback sends nothing.

    Written again before the commit, it goes out once, as it then stands.
    """
    once_after_commit(("fanout", activity.pk), partial(_fan_out_as_committed, activity.pk))


def _fan_out_as_committed(activity_pk: int) -> None:
    activity = FediActivity.objects.filter(pk=activity_pk).first()
    if activity is not None:
        enqueue_fanout(activity)


def enqueue_fanout(activity: FediActivity) -> int:
    """Write one ``FediDelivery`` per ``ACCEPTED`` follower, and start the sending."""
    # An import writes records, not announcements: a decade of viewings must not flood followers.
    # A withdrawal still goes, or a taken-back entry would stand on every server that read it.
    if activity.backfilled and activity.type not in WITHDRAWALS:
        return 0
    # A taken-down post is never sent again; a Delete wears the ``deleted_at`` of its note, so the
    # verb is read too.
    if activity.deleted_at and activity.type not in WITHDRAWALS:
        return 0
    # A post for named accounts goes to them, not to followers; an entry names nobody, so a private
    # one goes nowhere.
    if activity.visibility == Visibility.DIRECT:
        return 0
    followers = activity.actor.followers.filter(state=FediFollower.ACCEPTED)
    # A send that landed is ``sent``; a worker running code older than ``FediReach`` wrote only
    # that: count before the reset.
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
            # An edit fans out again and the row for the pair exists: reset, not duplicated;
            # ``FediReach`` keeps whether it ever landed.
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

                # Named outright: a rewritten activity has a row per fanout, and only this one is
                # about this send.
                deliver_activity.delay(activity.id, f.id, delivery.id)
            except Exception as exc:  # pragma: no cover - delivery errors
                log_evt("fanout.enqueue.error", follower_id=f.id, error=str(exc))
            created += 1
    log_evt("fanout.done", deliveries=created)
    return created
