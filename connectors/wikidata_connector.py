"""Wikidata, read for the identifiers it pairs with a film or a series.

Asked one question: given TMDB numbers this server already holds, which items
carry them, when were those items last edited, and which external identifiers
do they hold. One SPARQL query answers it for a whole batch, with a row per
identifier rather than per item, so a film carrying a hundred of them costs a
hundred short rows and not a cartesian product of every property it has.

``wdt:`` is what is read, which is Wikidata's own answer to "which value": the
preferred values of a property when it has any, otherwise the normal ones, never
the deprecated. And the edit date is read with them, because what this server
keeps is decided by how long an item has gone unedited — see
:mod:`moviebuff.wikidata_ids`.

The query service is shared by everybody and says so: a client is known by its
User-Agent, which has to name the software and a way to reach whoever runs it,
and one asked to slow down is told how long for. Both are kept here; deciding
what to do with a "come back later" is the caller's.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime

from moviebuff.catalogues import MOVIE, TV

from ._http import Answer, fetch

SPARQL_URL = "https://query.wikidata.org/sparql"

# Twenty-five TMDB numbers to a query. A well-known film carries a hundred and
# fifty identifiers or more, and the service writes some 560 bytes a row: fifty
# such films came to 4.3 MB on 2026-11-11, so twenty-five leave the cap below
# several times over, for the odd item carrying twice as many.
BATCH = 25
MAX_BYTES = 16 * 1024 * 1024
CONNECT_TIMEOUT = 5
READ_TIMEOUT = 30

# What a query service that asked us to wait without saying how long is given,
# and the longest it may ask: past an hour it is down rather than busy, and a
# worker should not be parked on its say-so.
DEFAULT_RETRY_AFTER = 60
MAX_RETRY_AFTER = 3600

# The property holding the TMDB number each kind is looked up by.
ANCHORS = {MOVIE: "P4947", TV: "P4983"}

# The properties this server has a name for, per kind, and what Wikidata writes in
# front of the slug where it names the kind of page in the value itself. A value
# without that prefix is some other kind of page — a season, a person — and names
# nothing of this kind. Every other property is kept under its own number.
_ANIME = {
    "P4086": ("mal", ""),
    "P8729": ("anilist", ""),
    "P5646": ("anidb", ""),
    "P11495": ("kitsu", ""),
}
PROVIDERS = {
    MOVIE: {
        "P345": ("imdb", ""),
        "P12196": ("tvdb", ""),
        "P8013": ("trakt", "movies/"),
        "P6127": ("letterboxd", ""),
        "P4529": ("douban", ""),
        "P5732": ("bangumi", ""),
        "P1265": ("allocine", ""),
        "P1258": ("rottentomatoes", "m/"),
        "P1712": ("metacritic", "movie/"),
        **_ANIME,
    },
    # Not the anime catalogues: they number a series season by season, and the
    # number Wikidata puts on a series' item is usually its first season's. Filed
    # on the series, it would answer for the whole of it before the anime tables
    # could place it on its season, so it is kept under its property's number.
    TV: {
        "P345": ("imdb", ""),
        "P4835": ("tvdb", ""),
        "P8600": ("tvmaze", ""),
        "P8013": ("trakt", "shows/"),
        "P1267": ("allocine", ""),
        "P1258": ("rottentomatoes", "tv/"),
        "P1712": ("metacritic", "tv/"),
    },
}

ENTITY = "http://www.wikidata.org/entity/"

QUERY = """
SELECT ?tmdb ?item ?modified ?property ?value WHERE {{
  VALUES ?tmdb {{ {numbers} }}
  ?item wdt:{anchor} ?tmdb ;
        schema:dateModified ?modified .
  OPTIONAL {{
    ?item ?direct ?value .
    ?property wikibase:directClaim ?direct ;
              wikibase:propertyType wikibase:ExternalId .
  }}
}}
"""


class WikidataError(Exception):
    """The query service could not be asked, or did not answer with results."""


class WikidataBusy(WikidataError):
    """The query service asked to be left alone for ``retry_after`` seconds."""

    def __init__(self, retry_after: int):
        super().__init__(f"asked to retry after {retry_after}s")
        self.retry_after = retry_after


@dataclass(frozen=True)
class WikidataItem:
    """One item carrying a TMDB number, as the query service last saw it.

    ``claims`` holds every external identifier the item carries, keyed by the
    property that states it (``P345``), with each of its values. ``modified`` is
    the item's last edit, which is ``None`` only for an answer missing it.
    """

    qid: str
    modified: datetime | None
    claims: dict[str, tuple[str, ...]] = field(default_factory=dict)


class WikidataConnector:
    """Ask the query service which items carry a batch of TMDB numbers."""

    def __init__(self, user_agent: str, url: str = SPARQL_URL):
        if not url.startswith("https://"):
            raise ValueError("the query service is only ever asked over https")
        if not user_agent:
            raise ValueError("Wikimedia refuses a client that does not say who it is")
        self.url = url
        self.user_agent = user_agent

    def items_for(self, kind: str, tmdb_ids) -> dict[int, list[WikidataItem]]:
        """Return the items carrying each of ``tmdb_ids``, keyed by that number.

        A number no item carries is absent from the answer. One carried by
        several items is given all of them: which is right is not for this
        client to guess.

        Raises :class:`WikidataBusy` when asked to slow down and
        :class:`WikidataError` on any other failure, so that a caller never
        mistakes an outage for "Wikidata has nothing on these".
        """
        numbers = sorted({int(number) for number in tmdb_ids})
        if not numbers:
            return {}
        if len(numbers) > BATCH:
            raise ValueError(f"at most {BATCH} numbers to a query")
        query = QUERY.format(
            anchor=ANCHORS[kind], numbers=" ".join(f'"{number}"' for number in numbers)
        )
        answer = fetch(
            "POST",
            self.url,
            headers={
                "Accept": "application/sparql-results+json",
                "User-Agent": self.user_agent,
            },
            data={"query": query},
            timeout=(CONNECT_TIMEOUT, READ_TIMEOUT),
            max_bytes=MAX_BYTES,
        )
        if answer is None:
            raise WikidataError("no answer")
        if answer.status in (429, 503):
            raise WikidataBusy(retry_after(answer))
        if answer.status != 200:
            raise WikidataError(f"answered {answer.status}")
        try:
            bindings = json.loads(answer.body)["results"]["bindings"]
        except (ValueError, KeyError, TypeError) as error:
            raise WikidataError("unreadable answer") from error
        return _items(bindings)


def retry_after(answer: Answer) -> int:
    """How long a busy service asked to be left alone, in seconds, within bounds.

    ``Retry-After`` is either a number of seconds or a date; anything else, or
    nothing, gets the default.
    """
    raw = (answer.headers.get("Retry-After") or "").strip()
    seconds = DEFAULT_RETRY_AFTER
    if raw.isdigit():
        seconds = int(raw)
    elif raw:
        try:
            seconds = int((parsedate_to_datetime(raw) - datetime.now(UTC)).total_seconds())
        except (TypeError, ValueError):
            seconds = DEFAULT_RETRY_AFTER
    return min(max(seconds, 1), MAX_RETRY_AFTER)


_TMDB = frozenset(ANCHORS.values())


def _items(bindings) -> dict[int, list[WikidataItem]]:
    """Fold the query's rows back into one item per QID, under each TMDB number."""
    found: dict[int, dict[str, dict]] = {}
    for row in bindings:
        try:
            number = int(row["tmdb"]["value"])
        except (KeyError, TypeError, ValueError):
            continue
        qid = _local_name(row.get("item"))
        if not qid.startswith("Q"):
            continue
        item = found.setdefault(number, {}).setdefault(
            qid, {"modified": _moment(row.get("modified")), "claims": {}}
        )
        prop = _local_name(row.get("property"))
        value = (row.get("value") or {}).get("value")
        # A TMDB number is a row's own anchor, which this server already holds.
        if prop.startswith("P") and prop not in _TMDB and isinstance(value, str) and value:
            values = item["claims"].setdefault(prop, [])
            if value not in values:
                values.append(value)
    return {
        number: [
            WikidataItem(
                qid=qid,
                modified=item["modified"],
                claims={prop: tuple(values) for prop, values in item["claims"].items()},
            )
            for qid, item in sorted(items.items())
        ]
        for number, items in found.items()
    }


def _local_name(binding) -> str:
    value = (binding or {}).get("value") or ""
    return value.removeprefix(ENTITY) if value.startswith(ENTITY) else ""


def _moment(binding) -> datetime | None:
    try:
        moment = datetime.fromisoformat((binding or {}).get("value") or "")
    except ValueError:
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=UTC)
