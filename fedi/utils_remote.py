"""Tell this server's addresses from a peer's, and find the film a local one names."""

from __future__ import annotations

import re
from urllib.parse import urlparse, urlunsplit

from django.conf import settings
from django.urls import NoReverseMatch, reverse

# The movie page every MovieBuff server serves, as its notes spell it.
MOVIE_PATH = re.compile(r"^/movies/details/(?P<id>\d+)/?$")

_HREF = re.compile(r'href="([^"]*)"')

# Past it an address names no row, and the database refuses to be asked.
_LARGEST_ROW_ID = 2**63 - 1

# A host and a path with nothing in front of them is still an address to whoever
# pasted it. Nothing shorter counts: a title with a dot in it must stay a title.
_LOOKS_LIKE_HOST = re.compile(r"^[\w-]+(?:\.[\w-]+)+(?::\d+)?(?:[/?#]|$)")

# A peer's markup is parsed while a page is drawn, and what that costs goes with more
# than its length. At every new paragraph html5lib rebuilds each formatting element
# still open, attributes included, and bleach reads every ``&`` of each one it rebuilds.
# html.parser stops at every ``&`` again for each layer Django strips, and every ``<``
# counts and not only one starting a tag, since ``<<<<p>p>p>p>`` is as deep as it looks.
# So length, ``<`` and ``&`` are each cut, and past what may lie inside tags a note is
# drawn as its words: a reply opening on 33 mentions has its sentence after them. Over
# 144 shapes built to spend them, the worst found takes bleach 0.51 s and 88 MiB in a
# fresh process and a strip 0.02 s; 20 notes with the worst of both hold a guest's
# /network 12.7 s under gunicorn (bleach 6.4, a desktop). An honest note runs under the
# cuts: ``&#39;`` for every apostrophe is about one ``&`` in 60 characters. ``<3`` and
# ``a < b`` start no tag.
PEER_MARKUP_MAX_CHARS = 12_000
PEER_MARKUP_MAX_TAGS = 256
PEER_MARKUP_MAX_AMPERSANDS = 512
# Ten links of Mastodon's with their spans are about 3000 characters in tags.
PEER_MARKUP_MAX_CHARS_IN_TAGS = 4096
# Within the caps, rebuilding still brings 4 KB out as 1.4 MB, which whatever stores it
# keeps for good. No honest note draws much more than it was sent.
PEER_MARKUP_MOST_DRAWN = 32_000

_HALF_A_TAG = re.compile(r"<[a-zA-Z/!?][^<>]*\Z")
_TAG = re.compile(r"""<[a-zA-Z/!?](?:[^>"'=]++|=\s*"[^"]*"|=\s*'[^']*'|["'=])*+>?""")


def markup_within_reach(markup: str) -> str:
    """Return a peer's markup, cut to what a page can afford to parse and marked as cut.

    Parsing closes whatever the cut leaves open. Half a tag comes off first: the
    parser would make it harmless, but by drawing it as words.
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
            # Nothing closes a tag without a ``>``, so ``a<b`` in a long comment is words.
            return ">" in markup[tag.start() :]
    return False


def address_spellings(text: str | None, *, limit: int = 8) -> list[str]:
    """Return the ways one pasted address may be spelled, as it was given first.

    What a reader pastes is rarely character for character what a server minted.
    An address copied out of a browser's bar comes back with a trailing slash,
    one shared through an app comes back with words added to count the sharing,
    one read off a page comes back with the fragment it was scrolled to, and one
    typed by hand comes back with no scheme at all. None of that changes which
    post or which film is meant, and every bit of it defeats an exact match —
    which is why an address is looked for under each spelling that means the
    same thing rather than under the one it happened to arrive in.

    Nothing is invented: the scheme, the host and the path are the ones given,
    written the several ways they are written. Anything this cannot read as an
    address yields nothing, so a search for a title is never mistaken for one.
    """
    text = (text or "").strip()
    if not text:
        return []
    if "://" not in text:
        if not _LOOKS_LIKE_HOST.match(text):
            return []
        # The only scheme a server publishes an address under.
        text = f"https://{text}"
    parsed = urlparse(text)
    host = (parsed.hostname or "").lower()
    if parsed.scheme not in ("http", "https") or not host:
        return []
    hosts = [host]
    # Both directions: a server may publish under ``www`` and be linked without
    # it as readily as the other way round.
    hosts.append(host[4:] if host.startswith("www.") else f"www.{host}")
    port = f":{parsed.port}" if parsed.port else ""
    paths = [parsed.path or "/"]
    trimmed = parsed.path.rstrip("/")
    if trimmed and trimmed != parsed.path:
        paths.append(trimmed)
    queries = [parsed.query, ""] if parsed.query else [""]
    spellings: list[str] = []
    # The fragment is dropped from all of them: it names a place inside a page,
    # never a page of its own.
    for name in hosts:
        for path in paths:
            for query in queries:
                url = urlunsplit((parsed.scheme, name + port, path, query, ""))
                if url not in spellings:
                    spellings.append(url)
    return spellings[:limit]


def peer_link(address) -> str:
    """Return a peer's address when a browser would open it as a page, or ``""``.

    Autoescaping leaves a scheme alone: ``javascript:`` in an ``href`` is the
    peer's script running as whoever clicks it. Drawing goes through here as well
    as storing, because a card is built from the payload as it was received.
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

    A name is whatever the peer's document said, and may have been stored before
    :func:`account_name` read it: one with a slash in it has no page to link to.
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

    What separates a post we hold the original of from one we hold a copy of,
    and so what decides whether it has a second address to be read at.
    """
    if not peer_link(iri):
        return False
    return (urlparse(iri).hostname or "").lower() == _local_host()


def local_movie_id(url: str | None) -> int | None:
    """Return the movie ``url`` names, but only when this server serves it.

    Every instance numbers its movies its own way, so the same path on a peer
    names a different movie here. A foreign URL therefore yields nothing rather
    than a plausible wrong answer.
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
    """Return the absolute address this server serves a film at.

    The one place that address is spelled, so that what a merge leaves behind as
    an alias and what a lookup goes looking for cannot drift apart.
    """
    from fedi.utils import absolute_url

    return absolute_url(reverse("movie_details", args=[movie_id]))


def local_movie(movie_id: int | None):
    """Return the film this server serves at ``movie_id``, following a merge.

    An id is not gone just because its row is: a film folded into another leaves
    its own page behind as an alias, so an address that stopped naming a row
    still names the film that row became. Everything resolving one of our own
    movie addresses goes through here, so a merge costs nobody their entries.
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
    """Point a note's movie links at this server's page for the same movie.

    A peer writes its own address into the note it publishes. Once both servers
    agree on which movie is meant, following that link has no reason to leave the
    site the reader is on.
    """
    if not html or not movie_path:
        return html

    def swap(match: re.Match) -> str:
        if MOVIE_PATH.match(urlparse(match.group(1)).path):
            return f'href="{movie_path}"'
        return match.group(0)

    return _HREF.sub(swap, html)
