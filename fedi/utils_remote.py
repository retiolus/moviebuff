"""Tell this server's addresses from a peer's, and find the film a local one names."""

from __future__ import annotations

import re
from urllib.parse import urlparse, urlunsplit

from django.conf import settings
from django.urls import NoReverseMatch, reverse

MOVIE_PATH = re.compile(r"^/movies/details/(?P<id>\d+)/?$")

_HREF = re.compile(r'href="([^"]*)"')

# Past it an address names no row, and the database refuses the query.
_LARGEST_ROW_ID = 2**63 - 1

# A bare host and path is still an address; nothing shorter counts, so a title with a dot stays a
# title.
_LOOKS_LIKE_HOST = re.compile(r"^[\w-]+(?:\.[\w-]+)+(?::\d+)?(?:[/?#]|$)")

# Peer markup is parsed while a page is drawn: html5lib rebuilds every open formatting element at
# each paragraph and bleach reads every ``&``, so length, ``<`` and ``&`` are capped.
PEER_MARKUP_MAX_CHARS = 12_000
PEER_MARKUP_MAX_TAGS = 256
PEER_MARKUP_MAX_AMPERSANDS = 512
PEER_MARKUP_MAX_CHARS_IN_TAGS = 4096
# Within the caps, rebuilding still brings 4 KB out as 1.4 MB, which is stored for good.
PEER_MARKUP_MOST_DRAWN = 32_000

_HALF_A_TAG = re.compile(r"<[a-zA-Z/!?][^<>]*\Z")
_TAG = re.compile(r"""<[a-zA-Z/!?](?:[^>"'=]++|=\s*"[^"]*"|=\s*'[^']*'|["'=])*+>?""")


def markup_within_reach(markup: str) -> str:
    """Return a peer's markup, cut to what a page can afford to parse and marked as cut.

    Half a tag comes off first, so it is drawn as words rather than parsed.
    """
    kept = markup[:PEER_MARKUP_MAX_CHARS]
    for mark, most in (("<", PEER_MARKUP_MAX_TAGS), ("&", PEER_MARKUP_MAX_AMPERSANDS)):
        kept = mark.join(kept.split(mark, most + 1)[: most + 1])
    return markup if kept == markup else _HALF_A_TAG.sub("", kept) + "…"


def holds_too_much_in_tags(markup: str) -> bool:
    """Tell whether its tags hold more than a parser can afford to rebuild at each paragraph."""
    in_tags = 0
    for tag in _TAG.finditer(markup):
        in_tags += len(tag[0])
        if in_tags > PEER_MARKUP_MAX_CHARS_IN_TAGS:
            return ">" in markup[tag.start() :]
    return False


def address_spellings(text: str | None, *, limit: int = 8) -> list[str]:
    """Return the ways one pasted address may be spelled, as it was given first.

    A trailing slash, sharing words, a fragment or no scheme each defeat an exact match.
    """
    text = (text or "").strip()
    if not text:
        return []
    if "://" not in text:
        if not _LOOKS_LIKE_HOST.match(text):
            return []
        text = f"https://{text}"
    try:
        parsed = urlparse(text)
        host = (parsed.hostname or "").lower()
        port = f":{parsed.port}" if parsed.port else ""
    except ValueError:
        return []
    if parsed.scheme not in ("http", "https") or not host:
        return []
    hosts = [host]
    # Both directions: a server may publish under ``www`` and be linked without it.
    hosts.append(host[4:] if host.startswith("www.") else f"www.{host}")
    paths = [parsed.path or "/"]
    trimmed = parsed.path.rstrip("/")
    if trimmed and trimmed != parsed.path:
        paths.append(trimmed)
    queries = [parsed.query, ""] if parsed.query else [""]
    spellings: list[str] = []
    # The fragment names a place inside a page, never a page.
    for name in hosts:
        for path in paths:
            for query in queries:
                url = urlunsplit((parsed.scheme, name + port, path, query, ""))
                if url not in spellings:
                    spellings.append(url)
    return spellings[:limit]


def peer_link(address) -> str:
    """Return a peer's address when a browser would open it as a page, or ``""``.

    Autoescaping leaves ``javascript:`` in an ``href``; applied when drawing too.
    """
    if not isinstance(address, str):
        return ""
    try:
        parsed = urlparse(address)
    except ValueError:
        return ""
    return address if parsed.scheme in ("http", "https") and parsed.hostname else ""


def remote_profile_url(host: str, username: str) -> str:
    """Return a peer's page on this server, or ``""`` for a name no address can hold.

    A stored name may contain a slash, which has no page.
    """
    try:
        return reverse("remote_profile", args=[host, username])
    except NoReverseMatch:
        return ""


def account_name(document: dict, *, otherwise: str = "") -> str:
    """Return the name an actor document gives its account, if a page here can bear it."""
    name = document.get("preferredUsername")
    return name if isinstance(name, str) and name and "/" not in name else otherwise


def display_name_in(document: dict) -> str:
    """Return what an actor document calls its account, in words or not at all."""
    name = document.get("name")
    return name if isinstance(name, str) and name else account_name(document)


def _local_host() -> str:
    """Return the host this server answers for."""
    return (urlparse(settings.ACTIVITYPUB_DOMAIN).hostname or "").lower()


def is_local_iri(iri: str | None) -> bool:
    """Whether an address names something this server published.

    Tells a post we hold the original of from a copy.
    """
    if not peer_link(iri):
        return False
    return (urlparse(iri).hostname or "").lower() == _local_host()


def local_movie_id(url: str | None) -> int | None:
    """Return the movie ``url`` names, but only when this server serves it.

    Every instance numbers its movies its own way: a foreign URL yields nothing, not a wrong answer.
    """
    if not url or not isinstance(url, str):
        return None
    try:
        parsed = urlparse(url)
    except ValueError:
        return None
    host = (parsed.hostname or "").lower()
    if host and host != _local_host():
        return None
    match = MOVIE_PATH.match(parsed.path)
    if not match:
        return None
    try:
        movie_id = int(match.group("id"))
    except ValueError:  # Past the digits Python agrees to read.
        return None
    return movie_id if movie_id <= _LARGEST_ROW_ID else None


def local_movie_url(movie_id: int) -> str:
    """Return the absolute address this server serves a film at; the one place it is spelled."""
    from fedi.utils import absolute_url

    return absolute_url(reverse("movie_details", args=[movie_id]))


def local_movie(movie_id: int | None):
    """Return the film this server serves at ``movie_id``, following a merge.

    A merged film's page stays as an alias; all resolving of our movie addresses goes through here.
    """
    from movies.models import Movie, MovieAlias

    if movie_id is None:
        return None
    movie = Movie.objects.filter(pk=movie_id).first()
    if movie is not None:
        return movie
    alias = MovieAlias.objects.filter(url=local_movie_url(movie_id)).select_related("movie").first()
    return alias.movie if alias is not None else None


def local_movie_id_in(html: str | None) -> int | None:
    """Return the movie a note of ours links to, from the first matching link."""
    for href in _HREF.findall(html if isinstance(html, str) else ""):
        movie_id = local_movie_id(href)
        if movie_id is not None:
            return movie_id
    return None


def localize_movie_links(html: str, movie_path: str) -> str:
    """Point a note's movie links at this server's page for the same movie."""
    if not html or not movie_path:
        return html

    def swap(match: re.Match) -> str:
        if MOVIE_PATH.match(urlparse(match.group(1)).path):
            return f'href="{movie_path}"'
        return match.group(0)

    return _HREF.sub(swap, html)
