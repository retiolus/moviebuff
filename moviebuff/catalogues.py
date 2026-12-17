"""Where a title is catalogued outside this server, as addresses written and read back.

One table for both directions: an address written but unreadable is an identity silently dropped.
"""

import re

MOVIE = "movie"
TV = "tv"

# Where a pairing of an id with a title came from, most authoritative first: an id names one thing,
# so a writer must lose.
SOURCE_MANUAL = "manual"
SOURCE_TMDB = "tmdb"
SOURCE_MAPPING = "mapping"
SOURCE_WIKIDATA = "wikidata"
SOURCE_PEER = "peer"
# A hand correction outranks TMDB, then the correspondence tables; Wikidata (open to anyone's
# edits) only fills what they leave; another server's word ranks last.
SOURCE_ORDER = (SOURCE_MANUAL, SOURCE_TMDB, SOURCE_MAPPING, SOURCE_WIKIDATA, SOURCE_PEER)
SOURCE_CHOICES = [
    (SOURCE_MANUAL, "Set by hand"),
    (SOURCE_TMDB, "TMDB"),
    (SOURCE_MAPPING, "Correspondence table"),
    (SOURCE_WIKIDATA, "Wikidata"),
    (SOURCE_PEER, "Published by a peer"),
]


def outranks(source, other) -> bool:
    """Say whether ``source`` is trusted over ``other``; equal ranks leave the record alone."""
    return source_rank(source) < source_rank(other)


def source_rank(source):
    """Return where a source sits, best first; an unranked source sits below every known one."""
    try:
        return SOURCE_ORDER.index(source)
    except ValueError:
        return len(SOURCE_ORDER)


def provider_pattern(named) -> str:
    """The pattern a table's ``provider`` matches: a name, or a Wikidata property such as ``P2603``.

    A string, not a validator: the connectors must not import the framework.
    """
    names = "|".join(re.escape(name) for name in named)
    return rf"^(?:{names}|P[1-9]\d*)$"


def _catalogue(template, pattern):
    return template, re.compile(r"^https?://(?:www\.)?" + pattern)


_ANIME = {
    "mal": _catalogue("https://myanimelist.net/anime/{}", r"myanimelist\.net/anime/(\d+)"),
    "anidb": _catalogue("https://anidb.net/anime/{}", r"anidb\.net/anime/(\d+)"),
    "anilist": _catalogue("https://anilist.co/anime/{}", r"anilist\.co/anime/(\d+)"),
    # Kitsu moved host and still answers on the old one: both read, the current one written.
    "kitsu": _catalogue("https://kitsu.io/anime/{}", r"kitsu\.(?:io|app)/anime/(\d+)"),
}

# IMDb numbers a film and a series in one sequence.
_IMDB = _catalogue("https://www.imdb.com/title/{}/", r"imdb\.com/title/(tt\d+)")
# Wikidata's item is the work as a whole: a season or episode never carries the series'
# (:func:`fedi.services.tv._series_ids_legible_at`).
_WIKIDATA = _catalogue("https://www.wikidata.org/wiki/{}", r"wikidata\.org/(?:wiki|entity)/(Q\d+)")

# Rotten Tomatoes' and Metacritic's slugs, in the characters Wikidata allows.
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


# TMDB gives a season and an episode their own address: a catalogue peer matches a season on this
# form and refuses the series' address.
_TMDB_SEASON = "https://www.themoviedb.org/tv/{}/season/{}"
_TMDB_EPISODE = "https://www.themoviedb.org/tv/{}/season/{}/episode/{}"


def tmdb_season_url(show_id, season_number):
    """The address TMDB serves one season at, or ``None`` short of both numbers: never a guess."""
    if show_id in (None, "") or season_number is None:
        return None
    return _TMDB_SEASON.format(show_id, season_number)


_TMDB_SEASON_READ = re.compile(r"^https?://(?:www\.)?themoviedb\.org/tv/(\d+)/season/(\d{1,6})/?$")


def tmdb_season_number(show_id, urls) -> int | None:
    """Return the season number a TMDB address of that series' season in ``urls`` gives."""
    for url in urls:
        found = _TMDB_SEASON_READ.match(url)
        if found and found[1] == str(show_id):
            return int(found[2])
    return None


def tmdb_episode_url(show_id, season_number, episode_number):
    if show_id in (None, "") or season_number is None or episode_number is None:
        return None
    return _TMDB_EPISODE.format(show_id, season_number, episode_number)


def catalogue_url(kind, provider, value):
    """Return the address ``provider`` serves this title at, or ``None``: never a guess."""
    entry = CATALOGUES.get(kind, {}).get(provider)
    if entry is None or value in (None, ""):
        return None
    return entry[0].format(value)


def catalogue_urls(kind, ids):
    """Return the addresses for ``ids`` (provider to value), in insertion order."""
    urls = []
    for provider, value in ids.items():
        url = catalogue_url(kind, provider, value)
        if url:
            urls.append(url)
    return urls


def ids_in(kind, urls):
    """Return every catalogue id readable out of ``urls``, as provider to value.

    The first address naming a catalogue wins; unrecognised addresses are passed over.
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
