"""TMDB's search endpoints, answered the way TMDB answers them in the tests.

A search asks the films and the series endpoints apart. Each answers with its
own kind only, so a fixture listing hits of both kinds is split here by the
endpoint asked, rather than every endpoint handing back the whole list.
"""


def page_of(results) -> dict:
    """One page of an answer, shaped as ``/search/*`` sends it."""
    return {"results": list(results), "total_pages": 1, "total_results": len(results)}


def by_endpoint(results):
    """Return a ``search_page`` stand-in answering each endpoint with its own kind.

    Hits are told apart by their ``media_type``, the way ``/search/multi``
    tags them; one without it counts as a film. ``multi`` still answers with
    the whole list.
    """

    def answer(endpoint, query, page=1, year=None, language=None):
        if endpoint == "multi":
            return page_of(results)
        return page_of([hit for hit in results if hit.get("media_type", "movie") == endpoint])

    return answer
