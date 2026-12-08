import functools
import unicodedata

import requests
import tmdbsimple as tmdb

# A request that never comes back would hold a worker: always pass a timeout.
CONNECT_TIMEOUT = 3.05
READ_TIMEOUT = 10


class TmdbUnavailable(Exception):
    """TMDB could not say whether it knows a title: unreachable, failing or refusing us.

    Not an answer about the title: the caller keeps the question open.
    """


def knows_no_such_title(error: Exception) -> bool:
    """Whether a failed read is TMDB answering that it holds no such thing."""
    response = getattr(error, "response", None)
    return response is not None and response.status_code == 404


def why_tmdb_failed(error: Exception) -> str:
    """Say what went wrong in words that quote nothing a ``requests`` error holds."""
    response = getattr(error, "response", None)
    return f"HTTP {response.status_code}" if response is not None else type(error).__name__


def _forget_the_key(error: requests.RequestException) -> None:
    """Strip a TMDB request's address from the error it raised.

    tmdbsimple puts the key in the query string, and ``requests`` quotes it everywhere.
    """
    status = error.response.status_code if error.response is not None else None
    error.args = (f"TMDB: {why_tmdb_failed(error)}",)
    error.__cause__ = None
    error.__context__ = None
    error.request = None
    if status:
        error.response = requests.Response()
        error.response.status_code = status


def _not_adult(results, keep=False) -> list:
    """Drop the hits TMDB flags ``adult``, unless ``keep``.

    Asked for all the same: without them TMDB also hides some titles it does not flag.
    """
    return [result for result in results or [] if keep or not result.get("adult")]


def plain_words(query: str) -> str:
    """Return ``query`` with Latin letters stripped of their accents and punctuation spaced out."""
    kept = []
    for char in unicodedata.normalize("NFC", query):
        kind = unicodedata.category(char)[0]
        if kind in "PSZC":
            kept.append(" ")
        elif kind == "L" and not char.isascii():
            decomposed = unicodedata.normalize("NFKD", char)
            base = "".join(part for part in decomposed if not unicodedata.combining(part))
            kept.append(base if base.isascii() and base.isalpha() else char)
        else:
            kept.append(char)
    return " ".join("".join(kept).split())


def _search(kind, query, **params) -> dict:
    """Ask one of TMDB's searches, again in plain words if the query's own find nothing.

    TMDB answers nothing to some exact titles, such as "Jeanne Dielman, 23, quai du Commerce".
    """
    answer = getattr(tmdb.Search(), kind)(query=query, **params)
    plain = plain_words(query)
    if not answer.get("total_results") and plain and plain != " ".join(query.split()):
        answer = getattr(tmdb.Search(), kind)(query=plain, **params)
    return answer


def _keeps_its_key(cls):
    """Guard every read of ``cls`` so a read added later cannot leak the key."""

    def guarded(read):
        @functools.wraps(read)
        def call(self, *args, **kwargs):
            try:
                return read(self, *args, **kwargs)
            except requests.RequestException as error:
                _forget_the_key(error)
                if self.raises_unavailable and not knows_no_such_title(error):
                    raise TmdbUnavailable(why_tmdb_failed(error)) from None
                raise

        return call

    for name, read in list(vars(cls).items()):
        if not name.startswith("_") and callable(read):
            setattr(cls, name, guarded(read))
    return cls


@_keeps_its_key
class TMDbConnector:
    def __init__(self, api_key, *, raises_unavailable=False):
        """``raises_unavailable`` tells a TMDB that could not answer from one that said no."""
        self.raises_unavailable = raises_unavailable
        tmdb.API_KEY = api_key
        tmdb.REQUESTS_TIMEOUT = (CONNECT_TIMEOUT, READ_TIMEOUT)

    def search_movie(self, query, year=None, adult=False):
        # ``year`` narrows a title nothing else identifies to one candidate instead of a page of
        # remakes.
        narrowed = {"year": year} if year else {}
        answer = _search("movie", query, include_adult=True, **narrowed)
        return _not_adult(answer.get("results"), adult)

    def get_movie_details(self, movie_id, append=None):
        movie = tmdb.Movies(movie_id)
        # `append` folds extra sections (credits, alternative titles) into the same response.
        if append:
            return movie.info(append_to_response=append)
        return movie.info()

    def find_movie_by_imdb(self, imdb_id):
        """Return the TMDB number of the film IMDb numbers ``imdb_id``, or ``None``."""
        found = tmdb.Find(imdb_id).info(external_source="imdb_id")
        films = found.get("movie_results") or []
        return films[0].get("id") if films else None

    def find_tmdb_id(self, external_id, source, is_movie):
        """Return TMDB's number for what another catalogue numbers ``external_id``, or ``None``.

        ``source`` is ``imdb_id`` or ``tvdb_id``.
        """
        found = tmdb.Find(external_id).info(external_source=source)
        results = found.get("movie_results" if is_movie else "tv_results") or []
        return results[0].get("id") if results else None

    def find_episode(self, external_id, source):
        """Return ``(series, season, episode)`` where TMDB files the episode another catalogue
        numbers, or ``None``.
        """
        found = tmdb.Find(external_id).info(external_source=source)
        for result in found.get("tv_episode_results") or []:
            try:
                return (
                    int(result["show_id"]),
                    int(result["season_number"]),
                    int(result["episode_number"]),
                )
            except (KeyError, TypeError, ValueError):
                continue
        return None

    def search_tv(self, query, year=None, adult=False):
        # TMDB narrows a series by the year it started, under its own name for it.
        narrowed = {"first_air_date_year": year} if year else {}
        answer = _search("tv", query, include_adult=True, **narrowed)
        return _not_adult(answer.get("results"), adult)

    def search_page(self, kind, query, *, page=1, year=None, language=None):
        """Return one page of a search, adult titles kept for the caller to drop."""
        params = {"page": page}
        if kind != "person":
            # Asked for titles only: adult performers would push the people a reader means off
            # the one page read.
            params["include_adult"] = True
        if language:
            params["language"] = language
        if year and kind == "movie":
            params["year"] = year
        elif year and kind == "tv":
            params["first_air_date_year"] = year
        answer = _search(kind, query, **params)
        if kind == "person":
            answer["results"] = _not_adult(answer.get("results"))
        return answer

    def get_person(self, person_id, append=None, language=None):
        # ``language`` translates the credits' titles and the biography.
        params = {}
        if append:
            params["append_to_response"] = append
        if language:
            params["language"] = language
        return tmdb.People(person_id).info(**params)

    def get_tv_details(self, tv_id, append=None):
        show = tmdb.TV(tv_id)
        if append:
            return show.info(append_to_response=append)
        return show.info()

    def get_tv_season_details(self, tv_id, season_number, append=None, language=None):
        # ``language`` translates the season and its episodes in one call.
        season = tmdb.TV_Seasons(tv_id, season_number)
        params = {}
        if append:
            params["append_to_response"] = append
        if language:
            params["language"] = language
        return season.info(**params)

    def get_tv_episode_groups(self, tv_id):
        return tmdb.TV(tv_id).episode_groups().get("results") or []

    def get_tv_episode_group(self, group_id):
        return tmdb.TV_Episode_Groups(group_id).info()

    def get_tv_episode_details(self, tv_id, season_number, episode_number, append=None):
        episode = tmdb.TV_Episodes(tv_id, season_number, episode_number)
        if append:
            return episode.info(append_to_response=append)
        return episode.info()
