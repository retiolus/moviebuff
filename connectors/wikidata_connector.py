"""Wikidata's identifiers for a film or series, one SPARQL query per batch of TMDB numbers.

The service knows clients by User-Agent (name plus contact) and says how long to wait.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime

from moviebuff.catalogues import MOVIE, TV

from ._http import Answer, fetch

SPARQL_URL = "https://query.wikidata.org/sparql"

# 25 TMDB numbers per query: a well-known item has 150+ identifiers at ~560 bytes a row (50 films
# came to 4.3 MB).
BATCH = 25
MAX_BYTES = 16 * 1024 * 1024
CONNECT_TIMEOUT = 5
READ_TIMEOUT = 30

# The wait given to a service that asks without saying how long, and its longest: past an hour it
# is down, not busy.
DEFAULT_RETRY_AFTER = 60
MAX_RETRY_AFTER = 3600

# The property holding the TMDB number each kind is looked up by.
ANCHORS = {MOVIE: "P4947", TV: "P4983"}

# Named properties per kind; a value without the kind's URL prefix is another kind of page.
# Every other property is kept under its own number.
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
    # Not the anime catalogues: Wikidata's series number is usually its first season's, so keep it
    # under the property number.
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
    """One item carrying a TMDB number: ``claims`` maps each property (``P345``) to its values,
    ``modified`` is the last edit.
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
        """Return the items carrying each of ``tmdb_ids``, keyed by number; several are all given.

        Raises :class:`WikidataBusy` when asked to slow down, :class:`WikidataError` otherwise.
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
    """How long a busy service asked to be left alone, in seconds, within bounds; ``Retry-After``
    is seconds or a date.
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
