"""Where a title is catalogued outside this server, in both directions.

Two servers name the same film differently — each numbers its own catalogue — so
the only thing they can agree on is an identifier neither of them owns. This is
the one place those identifiers are spelled as addresses: written into what this
server publishes, and read back out of what a peer publishes.

One table rather than a constant beside each caller, because the two directions
have to agree. An address this server writes and cannot read back is an identity
it silently drops, and that failure is invisible until two servers disagree
about what a note is even about.

The anime catalogues are listed once and used for both kinds: MyAnimeList and
its neighbours make no distinction between a film and a series — both are an
`anime` under a single numbering — which is exactly why a season of a show can
carry one of their ids while the show carries another.
"""

import re

MOVIE = "movie"
TV = "tv"


def _catalogue(template, pattern):
    """Pair the address a catalogue serves a title at with the way to read it back."""
    return template, re.compile(r"^https?://(?:www\.)?" + pattern)


_ANIME = {
    "mal": _catalogue(
        "https://myanimelist.net/anime/{}", r"myanimelist\.net/anime/(\d+)"
    ),
    "anidb": _catalogue("https://anidb.net/anime/{}", r"anidb\.net/anime/(\d+)"),
    "anilist": _catalogue("https://anilist.co/anime/{}", r"anilist\.co/anime/(\d+)"),
    # Kitsu moved host and still answers on the old one; both read, the current
    # one written.
    "kitsu": _catalogue(
        "https://kitsu.io/anime/{}", r"kitsu\.(?:io|app)/anime/(\d+)"
    ),
}

# IMDb numbers a film and a series in one sequence, so it reads the same either way.
_IMDB = _catalogue("https://www.imdb.com/title/{}/", r"imdb\.com/title/(tt\d+)")

CATALOGUES = {
    MOVIE: {
        "tmdb": _catalogue(
            "https://www.themoviedb.org/movie/{}", r"themoviedb\.org/movie/(\d+)"
        ),
        "imdb": _IMDB,
        "trakt": _catalogue("https://trakt.tv/movies/{}", r"trakt\.tv/movies/([\w-]+)"),
        **_ANIME,
    },
    TV: {
        "tmdb": _catalogue(
            "https://www.themoviedb.org/tv/{}", r"themoviedb\.org/tv/(\d+)"
        ),
        "imdb": _IMDB,
        "tvdb": _catalogue(
            "https://thetvdb.com/dereferrer/series/{}",
            r"thetvdb\.com/dereferrer/series/(\d+)",
        ),
        "tvmaze": _catalogue("https://www.tvmaze.com/shows/{}", r"tvmaze\.com/shows/(\d+)"),
        "trakt": _catalogue("https://trakt.tv/shows/{}", r"trakt\.tv/shows/([\w-]+)"),
        **_ANIME,
    },
}


def catalogue_url(kind, provider, value):
    """Return the address ``provider`` serves this title at, or ``None``.

    ``None`` for a provider this server has no address for, rather than a guess:
    an address that resolves to nothing is worse on the wire than saying nothing.
    """
    entry = CATALOGUES.get(kind, {}).get(provider)
    if entry is None or value in (None, ""):
        return None
    return entry[0].format(value)


def catalogue_urls(kind, ids):
    """Return the addresses for ``ids``, a mapping of provider to value.

    Insertion order is kept, so the caller decides what a reader sees first and
    two renders of one title publish the same list in the same order.
    """
    urls = []
    for provider, value in ids.items():
        url = catalogue_url(kind, provider, value)
        if url:
            urls.append(url)
    return urls


def ids_in(kind, urls):
    """Return every catalogue id readable out of ``urls``, as provider to value.

    The first address to name a catalogue wins, so a peer listing the same
    catalogue twice does not get to change its mind halfway down the list.
    Anything unrecognised is passed over: a peer is free to publish addresses
    that mean nothing here, and one of them is usually its own page.
    """
    found = {}
    for url in urls:
        if not isinstance(url, str) or not url:
            continue
        for provider, (_, pattern) in CATALOGUES.get(kind, {}).items():
            if provider in found:
                continue
            match = pattern.match(url)
            if match:
                found[provider] = match.group(1)
    return found
