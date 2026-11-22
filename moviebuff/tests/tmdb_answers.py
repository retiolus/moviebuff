"""TMDB's search endpoints, answered as TMDB does: each returns its own kind only."""


def page_of(results) -> dict:
    """One page of an answer, shaped as ``/search/*`` sends it."""
    return {"results": list(results), "total_pages": 1, "total_results": len(results)}


def by_endpoint(results):
    """Return a ``search_page`` stand-in answering each endpoint with its own kind.

    Hits are told apart by ``media_type``; one without it counts as a film.
    """

    def answer(endpoint, query, page=1, year=None, language=None):
        if endpoint == "multi":
            return page_of(results)
        return page_of([hit for hit in results if hit.get("media_type", "movie") == endpoint])

    return answer
