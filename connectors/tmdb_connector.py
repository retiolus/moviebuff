import functools

import requests
import tmdbsimple as tmdb

# TMDB is a third party on the far side of the internet, and a request that never
# comes back would hold a worker for as long as it feels like it.
CONNECT_TIMEOUT = 3.05
READ_TIMEOUT = 10


def why_tmdb_failed(error: Exception) -> str:
    """Say what went wrong in words that quote nothing a ``requests`` error holds."""
    response = getattr(error, "response", None)
    return f"HTTP {response.status_code}" if response is not None else type(error).__name__


def _forget_the_key(error: requests.RequestException) -> None:
    """Leave nothing of a TMDB request's address on the error it raised.

    tmdbsimple sends the key in the query string. ``requests`` quotes the address
    in its text, keeps it on the request and the response, and chains what urllib3
    said about it; past here, an error is logged, retried by Celery, stored on an
    import job and shown to a member. The class and the status stay: they are
    what a caller decides by.
    """
    status = error.response.status_code if error.response is not None else None
    error.args = (f"TMDB: {why_tmdb_failed(error)}",)
    error.__cause__ = None
    error.__context__ = None
    error.request = None
    if status:
        error.response = requests.Response()
        error.response.status_code = status


def _keeps_its_key(cls):
    """Guard every read of ``cls``, so a read added later cannot be the one that leaks."""

    def guarded(read):
        @functools.wraps(read)
        def call(self, *args, **kwargs):
            try:
                return read(self, *args, **kwargs)
            except requests.RequestException as error:
                _forget_the_key(error)
                raise

        return call

    for name, read in list(vars(cls).items()):
        if not name.startswith("_") and callable(read):
            setattr(cls, name, guarded(read))
    return cls


@_keeps_its_key
class TMDbConnector:
    def __init__(self, api_key):
        tmdb.API_KEY = api_key
        tmdb.REQUESTS_TIMEOUT = (CONNECT_TIMEOUT, READ_TIMEOUT)

    def search_movie(self, query, year=None):
        search = tmdb.Search()
        # ``year`` narrows to the films released that year, which is what turns a
        # title an import knows nothing else about into one candidate instead of
        # a page of remakes.
        if year:
            search.movie(query=query, year=year)
        else:
            search.movie(query=query)
        return search.results

    def get_movie_details(self, movie_id, append=None):
        movie = tmdb.Movies(movie_id)
        # `append` names the extra sections TMDB folds into the same response, so
        # credits or alternative titles cost nothing beyond this one request.
        if append:
            return movie.info(append_to_response=append)
        return movie.info()

    def search_tv(self, query, year=None):
        search = tmdb.Search()
        # TMDB narrows a series by the year it started, under its own name for it.
        if year:
            search.tv(query=query, first_air_date_year=year)
        else:
            search.tv(query=query)
        return search.results

    def search_page(self, kind, query, *, page=1, year=None, language=None):
        """Return one page of a search as TMDB sent it: results, and how many there are.

        ``kind`` is ``multi``, ``movie`` or ``tv``, the three endpoints a reader's
        search can reach. The whole response is returned rather than its results
        alone, because what a caller reading further than the first page needs is
        ``total_pages`` — how far it may go — and ``total_results``.
        """
        params = {"query": query, "page": page}
        if language:
            params["language"] = language
        if year and kind == "movie":
            params["year"] = year
        elif year and kind == "tv":
            params["first_air_date_year"] = year
        return getattr(tmdb.Search(), kind)(**params)

    def get_tv_details(self, tv_id, append=None):
        show = tmdb.TV(tv_id)
        if append:
            return show.info(append_to_response=append)
        return show.info()

    def get_tv_season_details(self, tv_id, season_number, append=None, language=None):
        # ``language`` asks for the season as TMDB translates it, episodes and
        # all: one call per language rather than one per episode.
        season = tmdb.TV_Seasons(tv_id, season_number)
        params = {}
        if append:
            params["append_to_response"] = append
        if language:
            params["language"] = language
        return season.info(**params)

    def get_tv_episode_details(self, tv_id, season_number, episode_number, append=None):
        episode = tmdb.TV_Episodes(tv_id, season_number, episode_number)
        if append:
            return episode.info(append_to_response=append)
        return episode.info()
