import functools

import requests
import tmdbsimple as tmdb

# TMDB is a third party on the far side of the internet, and a request that never
# comes back would hold a worker for as long as it feels like it.
CONNECT_TIMEOUT = 3.05
READ_TIMEOUT = 10


class TmdbUnavailable(Exception):
    """TMDB could not say whether it knows a title: unreachable, failing, or refusing us.

    Not an answer about the title, so whoever asked keeps the question open
    rather than recording that the title is unknown.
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

    def find_movie_by_imdb(self, imdb_id):
        """Return the TMDB number of the film IMDb numbers ``imdb_id``, or ``None``."""
        found = tmdb.Find(imdb_id).info(external_source="imdb_id")
        films = found.get("movie_results") or []
        return films[0].get("id") if films else None

    def find_tmdb_id(self, external_id, source, is_movie):
        """Return TMDB's number for what another catalogue numbers ``external_id``, or ``None``.

        ``source`` is how TMDB names that catalogue: ``imdb_id`` or ``tvdb_id``.
        """
        found = tmdb.Find(external_id).info(external_source=source)
        results = found.get("movie_results" if is_movie else "tv_results") or []
        return results[0].get("id") if results else None

    def find_episode(self, external_id, source):
        """Return where TMDB files the episode another catalogue numbers ``external_id``.

        As ``(series, season, episode)``, TMDB's series number and the episode's
        place in it, or ``None`` when TMDB keeps no episode under that number.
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

    def get_person(self, person_id, append=None, language=None):
        # ``language`` names the titles of the person's credits as TMDB translates
        # them, and their biography when it has one in that language.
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
        # ``language`` asks for the season as TMDB translates it, episodes and
        # all: one call per language rather than one per episode.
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
