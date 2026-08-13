"""The flat record a title carries: how it is read, and how it is stored.

TMDB knows more about a film or a series than the page has ever shown — what it
was called at home, whether it is finished, what it cost and made, who produced
it or aired it. Both media keep the same handful of shapes for it, and both read
them out of the same payloads, so the readers that decide those shapes live here
rather than being written twice, once per app.
"""

from django.utils.translation import get_language_info


def language_name(code):
    """Name a language in the reader's own, falling back to the raw TMDB code."""
    if not code:
        return ""
    try:
        return get_language_info(code)["name_translated"]
    except KeyError:
        return code.upper()


def tmdb_countries(entries):
    """Keep the code and the name of each production country, nothing else."""
    return [
        {"code": entry.get("iso_3166_1") or "", "name": entry.get("name") or ""}
        for entry in (entries or [])
        if entry.get("name")
    ]


def tmdb_names(entries):
    """Keep just the names out of a TMDB list of companies or networks."""
    return [entry["name"] for entry in (entries or []) if entry.get("name")]
