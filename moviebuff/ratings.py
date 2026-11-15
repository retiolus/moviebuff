"""External rating badges, shared by the movie and TV pages.

Both draw the same strip — a small source icon and a score from Rotten Tomatoes,
IMDb, Metacritic, Trakt or TMDB — so what a source is called, how its number
reads, and how long a fetched score is kept live here, in neither app. The apps
know how to reach a title's ids and which sources apply; this knows how to turn
those ids into badges and how to hold them.

The scores come from public, account-free endpoints (see ``connectors``). None of
this is identity or ever reaches the wire: it is a nicety on the page, cached so a
reader waits for it once, and absent without complaint when a source cannot be
reached.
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

# A fetched strip is kept a fortnight; a miss — nothing matched, or a source was
# down — is kept a day: long enough to spare the next reader the wait, short
# enough that a score that has since appeared is not hidden for weeks.
CACHE_TTL = 14 * 24 * 60 * 60
MISS_TTL = 24 * 60 * 60

PERCENT = "percent"
OUT_OF_10 = "out_of_10"
OUT_OF_100 = "out_of_100"

# How each source's number reads. The label and icon are the template's business,
# so a translator finds them where every other string is; this is only the scale.
_SCALES = {
    "rt_critic": PERCENT,
    "rt_audience": PERCENT,
    "imdb": OUT_OF_10,
    "tmdb": OUT_OF_10,
    "trakt": OUT_OF_10,
    "metacritic": OUT_OF_100,
}

# The order the badges sit in, headline scores first.
_ORDER = ["rt_critic", "rt_audience", "imdb", "tmdb", "metacritic", "trakt"]


def make_badge(source, value, count=None, url=None):
    """Return one badge as plain data, or ``None`` when there is no score.

    The template owns the icon, the label and the wording; this owns the number
    and the link out to the source, when there is one. A remote feed's value is
    coerced here, so a stray string is a missing badge rather than a raised error.
    """
    if source not in _SCALES or value is None:
        return None
    try:
        value = float(value)
    except (TypeError, ValueError):
        return None
    scale = _SCALES[source]
    # A zero on a points scale (IMDb, TMDB, Metacritic) is a title nobody has
    # rated, not a verdict of nought; a Rotten Tomatoes 0% is a real one, so kept.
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
    # Letterboxd resolves a film from its TMDB id, so no id of its own is needed.
    return f"https://letterboxd.com/tmdb/{tmdb_id}" if tmdb_id else None


def person_links(*, tmdb_id, imdb_id):
    """The 'More at' row for a person: their pages on TMDB and IMDb."""
    links = [
        _link("tmdb", "TMDB", f"https://www.themoviedb.org/person/{tmdb_id}" if tmdb_id else None),
        _link("imdb", "IMDb", f"https://www.imdb.com/name/{imdb_id}/" if imdb_id else None),
    ]
    return [link for link in links if link]


def movie_links(*, tmdb_id, imdb_id):
    """The 'More at' row for a film: where to open it on each service that has it."""
    links = [
        _link("tmdb", "TMDB", tmdb_movie_url(tmdb_id)),
        _link("imdb", "IMDb", imdb_url(imdb_id)),
        _link("letterboxd", "Letterboxd", letterboxd_url(tmdb_id)),
    ]
    return [link for link in links if link]


# The catalogues a series links to after TMDB, in the order a reader meets them.
# The anime ones close the row: only an anime has their numbers, and a season of
# one carries its own.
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
    """The 'More at' row for a show: TMDB, then every catalogue whose number is held.

    ``ids`` maps a provider to the show's number there, as read from the database:
    a catalogue the show has no number in is left out rather than searched.
    """
    links = [_link("tmdb", "TMDB", tmdb_show_url(tmdb_id))]
    links += [_catalogue_link(provider, name, ids) for provider, name in _SERIES_CATALOGUES]
    return [link for link in links if link]


def season_links(*, tmdb_id, season_number, trakt_slug=None, ids=None):
    """The 'More at' row for a season: TMDB and Trakt under the show, and its anime numbers.

    TMDB and Trakt address a season as a path under the show. The anime
    catalogues number each season as a work of its own, so a season carries its
    own number there. The series' other numbers name the whole of it and are left
    to the series' page.
    """
    links = [
        _link("tmdb", "TMDB", tmdb_season_url(tmdb_id, season_number)),
        _link("trakt", "Trakt", _trakt_url(trakt_slug, season_number)),
    ]
    links += [_catalogue_link(provider, name, ids or {}) for provider, name in _ANIME_CATALOGUES]
    return [link for link in links if link]


def episode_links(*, tmdb_id, season_number, episode_number, trakt_slug=None, ids=None):
    """The 'More at' row for an episode: TMDB and Trakt under the show, then its own numbers.

    IMDb and TheTVDB give an episode a number of its own, kept apart from the
    series'; an episode holding none of theirs is not linked to either.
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
    """Drop the empties and put the badges in their fixed reading order."""
    kept = [b for b in badges if b]
    return sorted(kept, key=lambda b: _ORDER.index(b["source"]))


# The version bumps whenever the cached badge shape changes, so a strip stored by
# an older build is ignored rather than rendered half-formed (v2 added the links).
def movie_cache_key(pk):
    return f"ratings:v2:movie:{pk}"


def tv_cache_key(level, pk):
    return f"ratings:v2:tv:{level}:{pk}"


# The fragment endpoints reach out to a third party, so a client is throttled the
# way the inbox is: id enumeration cannot fan a burst of fetches out through us.
FETCH_RATELIMIT = 30


def may_fetch(ip):
    """Whether this client may set off another cold rating fetch this minute.

    The window, and the rule that a request carrying no address is let through
    rather than refused, are :func:`moviebuff.throttle.within_budget`'s and are
    stated once there. What is left here is what a rating fetch is counted per
    and how much of it a client gets.
    """
    return within_budget("ratings:fetch", ip, FETCH_RATELIMIT)


def tmdb_badge(vote_average, vote_count=None, url=None):
    """The one badge that needs no call — TMDB is already on the row."""
    return make_badge("tmdb", vote_average, vote_count, url=url)


def movie_badges(*, tmdb_id, title, year, imdb_id, vote_average=None, vote_count=None):
    """A movie's full external strip. The two network calls run side by side."""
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
    """A show's external strip: Rotten Tomatoes reaches shows, the rest do not."""
    rt = RottenTomatoesConnector().get_tv_ratings(title, year)
    tmdb = make_badge("tmdb", vote_average, vote_count, url=tmdb_show_url(tmdb_id))
    return order_badges([tmdb, *_rt_badges(rt)])


def episode_badges(*, tmdb_id, season_number, episode_number):
    """An episode's strip: TMDB scores episodes, which the row does not store."""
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
