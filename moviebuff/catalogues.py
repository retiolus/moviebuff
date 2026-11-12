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

# Where a pairing of an id with a title came from, most authoritative first.
#
# An id names one thing, so a pairing is exclusive and somebody has to lose when
# two writers disagree. Without this, the first writer won for good and no later
# one could put it right — not a peer, not TMDB, not a correction made by hand
# after a bad run. Which writer is trusted is the whole question, so it is asked
# once, here, and answered the same way for a film and for a series.
SOURCE_MANUAL = "manual"
SOURCE_TMDB = "tmdb"
SOURCE_MAPPING = "mapping"
SOURCE_WIKIDATA = "wikidata"
SOURCE_PEER = "peer"
# A person putting a pairing right by hand outranks TMDB: a correction that the
# next refresh undid would not be a correction. Below TMDB come the curated
# correspondence tables, which join catalogues TMDB says nothing about. Wikidata
# fills what those leave empty and overturns none of it: anybody may edit it,
# and the anime tables file a MyAnimeList number per season where Wikidata often
# puts one on the whole series. Last comes what another server published —
# believed, since it is usually right, but never at the cost of what this server
# established on its own.
SOURCE_ORDER = (SOURCE_MANUAL, SOURCE_TMDB, SOURCE_MAPPING, SOURCE_WIKIDATA, SOURCE_PEER)
SOURCE_CHOICES = [
    (SOURCE_MANUAL, "Set by hand"),
    (SOURCE_TMDB, "TMDB"),
    (SOURCE_MAPPING, "Correspondence table"),
    (SOURCE_WIKIDATA, "Wikidata"),
    (SOURCE_PEER, "Published by a peer"),
]


def outranks(source, other) -> bool:
    """Say whether ``source`` is trusted over ``other`` when the two disagree.

    Strictly: equal ranks leave what is already recorded alone, so a second
    writer of the same standing does not get to overturn the first.
    """
    return source_rank(source) < source_rank(other)


def source_rank(source):
    """Return where a source sits, best first, unknown ones below every known one.

    Failing weak rather than strong: a source nobody has ranked cannot displace
    a pairing this server established, and is itself displaceable later.
    """
    try:
        return SOURCE_ORDER.index(source)
    except ValueError:
        return len(SOURCE_ORDER)


def provider_pattern(named) -> str:
    """The pattern an identifier table's ``provider`` matches: a name, or a property.

    Wikidata states every identifier it holds under a property number, and the
    tables keep the ones this server has no name for under that number (``P2603``)
    rather than drop them. A string, not a validator, so this module stays free of
    the framework the connectors must not import.
    """
    names = "|".join(re.escape(name) for name in named)
    return rf"^(?:{names}|P[1-9]\d*)$"


def _catalogue(template, pattern):
    """Pair the address a catalogue serves a title at with the way to read it back."""
    return template, re.compile(r"^https?://(?:www\.)?" + pattern)


_ANIME = {
    "mal": _catalogue("https://myanimelist.net/anime/{}", r"myanimelist\.net/anime/(\d+)"),
    "anidb": _catalogue("https://anidb.net/anime/{}", r"anidb\.net/anime/(\d+)"),
    "anilist": _catalogue("https://anilist.co/anime/{}", r"anilist\.co/anime/(\d+)"),
    # Kitsu moved host and still answers on the old one; both read, the current
    # one written.
    "kitsu": _catalogue("https://kitsu.io/anime/{}", r"kitsu\.(?:io|app)/anime/(\d+)"),
}

# IMDb numbers a film and a series in one sequence, so it reads the same either way.
_IMDB = _catalogue("https://www.imdb.com/title/{}/", r"imdb\.com/title/(tt\d+)")
# Wikidata numbers every item in one sequence too. Its item is the work as a whole,
# which is why a season or an episode never carries the series' — see
# :func:`fedi.services.tv._series_ids_legible_at`.
_WIKIDATA = _catalogue("https://www.wikidata.org/wiki/{}", r"wikidata\.org/(?:wiki|entity)/(Q\d+)")

# Rotten Tomatoes' and Metacritic's slugs, in the characters Wikidata allows them.
_RT_SLUG = r"([0-9A-Za-z_][-0-9A-Za-z_'.]*)"
_METACRITIC_SLUG = r"([-a-z0-9!+_()]+)"

CATALOGUES = {
    MOVIE: {
        "tmdb": _catalogue("https://www.themoviedb.org/movie/{}", r"themoviedb\.org/movie/(\d+)"),
        "imdb": _IMDB,
        "wikidata": _WIKIDATA,
        "tvdb": _catalogue(
            "https://thetvdb.com/dereferrer/movie/{}", r"thetvdb\.com/dereferrer/movie/(\d+)"
        ),
        "trakt": _catalogue("https://trakt.tv/movies/{}", r"trakt\.tv/movies/([\w-]+)"),
        "letterboxd": _catalogue(
            "https://letterboxd.com/film/{}/", r"letterboxd\.com/film/([a-z0-9-]+)"
        ),
        # Douban and Bangumi file a series by season, so only a film carries theirs.
        "douban": _catalogue(
            "https://movie.douban.com/subject/{}/", r"movie\.douban\.com/subject/(\d+)"
        ),
        "bangumi": _catalogue("https://bgm.tv/subject/{}", r"(?:bgm|bangumi)\.tv/subject/(\d+)"),
        "allocine": _catalogue(
            "https://www.allocine.fr/film/fichefilm_gen_cfilm={}.html",
            r"allocine\.fr/film/fichefilm_gen_cfilm=(\d+)\.html",
        ),
        "rottentomatoes": _catalogue(
            "https://www.rottentomatoes.com/m/{}", r"rottentomatoes\.com/m/" + _RT_SLUG
        ),
        "metacritic": _catalogue(
            "https://www.metacritic.com/movie/{}", r"metacritic\.com/movie/" + _METACRITIC_SLUG
        ),
        **_ANIME,
    },
    TV: {
        "tmdb": _catalogue("https://www.themoviedb.org/tv/{}", r"themoviedb\.org/tv/(\d+)"),
        "imdb": _IMDB,
        "wikidata": _WIKIDATA,
        "tvdb": _catalogue(
            "https://thetvdb.com/dereferrer/series/{}",
            r"thetvdb\.com/dereferrer/series/(\d+)",
        ),
        "tvmaze": _catalogue("https://www.tvmaze.com/shows/{}", r"tvmaze\.com/shows/(\d+)"),
        "trakt": _catalogue("https://trakt.tv/shows/{}", r"trakt\.tv/shows/([\w-]+)"),
        "allocine": _catalogue(
            "https://www.allocine.fr/series/ficheserie_gen_cserie={}.html",
            r"allocine\.fr/series/ficheserie_gen_cserie=(\d+)\.html",
        ),
        "rottentomatoes": _catalogue(
            "https://www.rottentomatoes.com/tv/{}", r"rottentomatoes\.com/tv/" + _RT_SLUG
        ),
        "metacritic": _catalogue(
            "https://www.metacritic.com/tv/{}", r"metacritic\.com/tv/" + _METACRITIC_SLUG
        ),
        **_ANIME,
    },
}


# TMDB is the one catalogue that gives a season and an episode an address of
# their own rather than routing both through the series. That matters on the
# wire: a catalogue peer matches a season on exactly this form and refuses the
# series' address for it, since that address names a different kind of thing than
# the document it sits in — so a season published with the series' addresses
# alone arrives with nothing to be matched on at all. Spelled here beside the
# series' own addresses rather than improvised where they are built.
_TMDB_SEASON = "https://www.themoviedb.org/tv/{}/season/{}"
_TMDB_EPISODE = "https://www.themoviedb.org/tv/{}/season/{}/episode/{}"


def tmdb_season_url(show_id, season_number):
    """The address TMDB serves one season at, or ``None`` short of both numbers.

    ``None`` rather than a guess, for the same reason :func:`catalogue_url` gives
    one: an address that resolves to nothing is worse on the wire than silence.
    """
    if show_id in (None, "") or season_number is None:
        return None
    return _TMDB_SEASON.format(show_id, season_number)


def tmdb_episode_url(show_id, season_number, episode_number):
    """The address TMDB serves one episode at, or ``None`` short of all three."""
    if show_id in (None, "") or season_number is None or episode_number is None:
        return None
    return _TMDB_EPISODE.format(show_id, season_number, episode_number)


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
