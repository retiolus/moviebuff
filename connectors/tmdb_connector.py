import tmdbsimple as tmdb

# TMDB is a third party on the far side of the internet, and a request that never
# comes back would hold a worker for as long as it feels like it.
CONNECT_TIMEOUT = 3.05
READ_TIMEOUT = 10


class TMDbConnector:
    def __init__(self, api_key):
        tmdb.API_KEY = api_key
        tmdb.REQUESTS_TIMEOUT = (CONNECT_TIMEOUT, READ_TIMEOUT)

    def search_movie(self, query):
        search = tmdb.Search()
        response = search.movie(query=query)
        return search.results

    def get_movie_details(self, movie_id, append=None):
        movie = tmdb.Movies(movie_id)
        # `append` names the extra sections TMDB folds into the same response, so
        # credits or alternative titles cost nothing beyond this one request.
        if append:
            return movie.info(append_to_response=append)
        return movie.info()
