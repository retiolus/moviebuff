"""A recap's pictures in words, for whoever cannot see them."""

from __future__ import annotations

from django.utils.formats import date_format
from django.utils.translation import gettext as _
from django.utils.translation import ngettext

from .models import POST, Moment

# Titles named in a picture's description; the picture shows more.
NAMED = 5


def card_words(name: str, page: dict) -> str:
    """The year in its figures, as the link's picture shows it."""
    totals = page["totals"]
    films, episodes, hours = totals["films"], totals["episodes"], totals["hours"]
    counted = [
        (films, ngettext("%(counter)s movie", "%(counter)s movies", films)),
        (episodes, ngettext("%(counter)s episode", "%(counter)s episodes", episodes)),
        (hours, ngettext("%(counter)s hour watched", "%(counter)s hours watched", hours)),
    ]
    figures = [said % {"counter": count} for count, said in counted if count]
    said = {"year": page["year"], "name": name, "figures": ", ".join(figures)}
    if page["until"]:
        said["day"] = date_format(page["until"], "j F")
        return _("The year %(year)s of @%(name)s on MovieBuff, as of %(day)s: %(figures)s.") % said
    return _("The year %(year)s of @%(name)s on MovieBuff: %(figures)s.") % said


def _named(titles) -> str:
    return ", ".join(title.display_title for title in list(titles)[:NAMED])


def _summary(name: str, page: dict) -> str:
    said = card_words(name, page)
    if page["best"]:
        said += " " + _("Top title: %(title)s.") % {"title": page["best"][0]["title"].display_title}
    return said


def _movies(page: dict) -> str:
    count = page["totals"]["films"]
    return ngettext(
        "%(counter)s movie watched in %(year)s, among them %(titles)s.",
        "%(counter)s movies watched in %(year)s, among them %(titles)s.",
        count,
    ) % {
        "counter": count,
        "year": page["year"],
        "titles": _named(movie for movie, _viewing in page["wall"]),
    }


def _best(page: dict) -> str:
    return _("Best rated in %(year)s: %(titles)s.") % {
        "year": page["year"],
        "titles": _named(row["title"] for row in page["best"]),
    }


def _genres(page: dict) -> str:
    parts = [part for part in page["genres"] if part["key"]][:NAMED]
    return _("Genres of %(year)s: %(shares)s.") % {
        "year": page["year"],
        "shares": ", ".join(
            _("%(genre)s %(percent)s%%") % {"genre": part["label"], "percent": part["percent"]}
            for part in parts
        ),
    }


def _series(page: dict) -> str:
    count = page["totals"]["episodes"]
    return ngettext(
        "%(counter)s episode watched in %(year)s, from %(titles)s.",
        "%(counter)s episodes watched in %(year)s, from %(titles)s.",
        count,
    ) % {
        "counter": count,
        "year": page["year"],
        "titles": _named(drawn["row"].show for drawn in page["series"]["rows"]),
    }


def descriptions(name: str, page: dict, moments: list[str]) -> dict[str, str]:
    """What each of ``moments`` shows, the link's picture being ``POST``."""
    said = {
        POST: lambda: card_words(name, page),
        Moment.SUMMARY: lambda: _summary(name, page),
        Moment.MOVIES: lambda: _movies(page),
        Moment.BEST: lambda: _best(page),
        Moment.GENRES: lambda: _genres(page),
        Moment.SERIES: lambda: _series(page),
    }
    return {moment: said[moment]() for moment in moments}
