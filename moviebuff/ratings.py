"""External rating badges shared by the movie and TV pages: names, scales and cache lifetimes.

Cached so a reader waits once; a source that cannot be reached is absent without complaint.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor

import requests
from django.conf import settings

from connectors.radarr_ratings_connector import RadarrRatingsConnector
from connectors.rottentomatoes_connector import RottenTomatoesConnector
from connectors.tmdb_connector import TMDbConnector
from moviebuff.catalogues import TV, catalogue_url
from moviebuff.throttle import within_budget

# A fetched strip is kept a fortnight; a miss is kept a day so a newly appeared score is not hidden
# for weeks.
CACHE_TTL = 14 * 24 * 60 * 60
MISS_TTL = 24 * 60 * 60

PERCENT = "percent"
OUT_OF_10 = "out_of_10"
OUT_OF_100 = "out_of_100"

# How each source's number reads; labels and icons are the template's, for translators.
_SCALES = {
    "rt_critic": PERCENT,
    "rt_audience": PERCENT,
    "imdb": OUT_OF_10,
    "tmdb": OUT_OF_10,
    "trakt": OUT_OF_10,
    "metacritic": OUT_OF_100,
}

_ORDER = ["rt_critic", "rt_audience", "imdb", "tmdb", "metacritic", "trakt"]


def make_badge(source, value, count=None, url=None):
    """Return one badge as plain data, or ``None`` when there is no score.

    A remote feed's value is coerced here: a stray string is a missing badge, not an error.
    """
    if source not in _SCALES or value is None:
        return None
    try:
        value = float(value)
    except (TypeError, ValueError):
        return None
    scale = _SCALES[source]
    # A zero on a points scale is a title nobody rated, not a verdict; a Rotten Tomatoes 0% is real.
    if value == 0 and scale != PERCENT:
        return None
    if scale == PERCENT:
        display = f"{round(value)}%"
    elif scale == OUT_OF_100:
        display = str(round(value))
    else:
        display = f"{value:.1f}"
    return {
        "source": source,
        "scale": scale,
        "display": display,
        "count": count or None,
        "url": url,
    }


def tmdb_movie_url(tmdb_id):
    return f"https://www.themoviedb.org/movie/{tmdb_id}" if tmdb_id else None


def tmdb_show_url(tmdb_id):
    return f"https://www.themoviedb.org/tv/{tmdb_id}" if tmdb_id else None


def tmdb_episode_url(tmdb_id, season_number, episode_number):
    if not tmdb_id:
        return None
    return (
        f"https://www.themoviedb.org/tv/{tmdb_id}/season/{season_number}/episode/{episode_number}"
    )


def tmdb_season_url(tmdb_id, season_number):
    if not tmdb_id:
        return None
    return f"https://www.themoviedb.org/tv/{tmdb_id}/season/{season_number}"


def imdb_url(imdb_id):
    return f"https://www.imdb.com/title/{imdb_id}/" if imdb_id else None


def letterboxd_url(tmdb_id):
    # Letterboxd resolves a film from its TMDB id.
    return f"https://letterboxd.com/tmdb/{tmdb_id}" if tmdb_id else None


def person_links(*, tmdb_id, imdb_id):
    links = [
        _link("tmdb", "TMDB", f"https://www.themoviedb.org/person/{tmdb_id}" if tmdb_id else None),
        _link("imdb", "IMDb", f"https://www.imdb.com/name/{imdb_id}/" if imdb_id else None),
    ]
    return [link for link in links if link]


def movie_links(*, tmdb_id, imdb_id):
    links = [
        _link("tmdb", "TMDB", tmdb_movie_url(tmdb_id)),
        _link("imdb", "IMDb", imdb_url(imdb_id)),
        _link("letterboxd", "Letterboxd", letterboxd_url(tmdb_id)),
    ]
    return [link for link in links if link]


# Catalogues a series links to after TMDB; the anime ones close the row, and a season carries its
# own.
_ANIME_CATALOGUES = (("mal", "MyAnimeList"), ("anilist", "AniList"))
_SERIES_CATALOGUES = (
    ("imdb", "IMDb"),
    ("wikidata", "Wikidata"),
    ("tvdb", "TheTVDB"),
    ("tvmaze", "TVmaze"),
    ("trakt", "Trakt"),
    ("allocine", "AlloCiné"),
    *_ANIME_CATALOGUES,
)


def show_links(*, tmdb_id, ids):
    """The 'More at' row for a show: TMDB, then every catalogue whose number is held."""
    links = [_link("tmdb", "TMDB", tmdb_show_url(tmdb_id))]
    links += [_catalogue_link(provider, name, ids) for provider, name in _SERIES_CATALOGUES]
    return [link for link in links if link]


def season_links(*, tmdb_id, season_number, trakt_slug=None, ids=None):
    """The 'More at' row for a season: TMDB and Trakt under the show, and its anime numbers.

    Anime catalogues number each season as a work of its own; the series' numbers stay on its page.
    """
    links = [
        _link("tmdb", "TMDB", tmdb_season_url(tmdb_id, season_number)),
        _link("trakt", "Trakt", _trakt_url(trakt_slug, season_number)),
    ]
    links += [_catalogue_link(provider, name, ids or {}) for provider, name in _ANIME_CATALOGUES]
    return [link for link in links if link]


def episode_links(*, tmdb_id, season_number, episode_number, trakt_slug=None, ids=None):
    """The 'More at' row for an episode: TMDB and Trakt under the show, then its own numbers.

    An episode holding no IMDb or TheTVDB number is not linked to either.
    """
    ids = ids or {}
    links = [
        _link("tmdb", "TMDB", tmdb_episode_url(tmdb_id, season_number, episode_number)),
        _catalogue_link("imdb", "IMDb", ids),
        _link("tvdb", "TheTVDB", _tvdb_episode_url(ids.get("tvdb_episode"))),
        _link("trakt", "Trakt", _trakt_url(trakt_slug, season_number, episode_number)),
    ]
    return [link for link in links if link]


def _catalogue_link(provider, name, ids):
    return _link(provider, name, catalogue_url(TV, provider, ids.get(provider)))


def _trakt_url(slug, season_number, episode_number=None):
    show = catalogue_url(TV, "trakt", slug)
    if show is None or season_number is None:
        return None
    url = f"{show}/seasons/{season_number}"
    return url if episode_number is None else f"{url}/episodes/{episode_number}"


def _tvdb_episode_url(tvdb_id):
    return f"https://thetvdb.com/dereferrer/episode/{tvdb_id}" if tvdb_id else None


def _link(source, name, url):
    return {"source": source, "name": name, "url": url} if url else None


def order_badges(badges):
    kept = [b for b in badges if b]
    return sorted(kept, key=lambda b: _ORDER.index(b["source"]))


# Bumped when the cached badge shape changes, so an older strip is ignored, not rendered half-
# formed.
def movie_cache_key(pk):
    return f"ratings:v2:movie:{pk}"


def tv_cache_key(level, pk):
    return f"ratings:v2:tv:{level}:{pk}"


# Fragment endpoints reach a third party: throttled like the inbox so id enumeration cannot fan out
# through us.
FETCH_RATELIMIT = 30


def may_fetch(ip):
    """Whether this client may set off another cold rating fetch this minute."""
    return within_budget("ratings:fetch", ip, FETCH_RATELIMIT)


def tmdb_badge(vote_average, vote_count=None, url=None):
    return make_badge("tmdb", vote_average, vote_count, url=url)


def movie_badges(*, tmdb_id, title, year, imdb_id, vote_average=None, vote_count=None):
    """A movie's full external strip; the two network calls run side by side."""
    with ThreadPoolExecutor(max_workers=2) as pool:
        rt_future = pool.submit(RottenTomatoesConnector().get_movie_ratings, title, year)
        radarr_future = pool.submit(RadarrRatingsConnector().get_movie_ratings, imdb_id)
        rt = rt_future.result()
        radarr = radarr_future.result()
    badges = [make_badge("tmdb", vote_average, vote_count, url=tmdb_movie_url(tmdb_id))]
    badges += _rt_badges(rt)
    imdb_link = imdb_url(imdb_id)
    for key in ("imdb", "metacritic", "trakt"):
        entry = (radarr or {}).get(key)
        if entry:
            url = imdb_link if key == "imdb" else None
            badges.append(make_badge(key, entry["value"], entry["count"], url=url))
    return order_badges(badges)


def show_badges(*, tmdb_id, title, year, vote_average=None, vote_count=None):
    rt = RottenTomatoesConnector().get_tv_ratings(title, year)
    tmdb = make_badge("tmdb", vote_average, vote_count, url=tmdb_show_url(tmdb_id))
    return order_badges([tmdb, *_rt_badges(rt)])


def episode_badges(*, tmdb_id, season_number, episode_number):
    if not tmdb_id:
        return []
    try:
        data = TMDbConnector(api_key=settings.TMDB_API_KEY).get_tv_episode_details(
            tmdb_id, season_number, episode_number
        )
    except (requests.RequestException, ValueError):
        return []
    if not isinstance(data, dict):
        return []
    url = tmdb_episode_url(tmdb_id, season_number, episode_number)
    return order_badges(
        [make_badge("tmdb", data.get("vote_average"), data.get("vote_count"), url=url)]
    )


def _rt_badges(rt):
    if not rt:
        return []
    url = rt.get("url")
    return [
        make_badge("rt_critic", rt.get("critics_score"), url=url),
        make_badge("rt_audience", rt.get("audience_score"), url=url),
    ]
