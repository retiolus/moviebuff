"""Name who made a title the way a catalogue peer files its people.

NeoDB keeps the people of a film, a series and a season in ``director``,
``playwright`` and ``actor``, and copies them key by key from the document it
fetches, only into a field it holds nothing in yet. Each is a list of plain
names: it checks the copied fields against a list-of-strings schema once they
are in, so a richer entry would fail the reading of the whole document.

What goes into each list is what that catalogue's own TMDB reader puts there, so
a record filled from this server says what it would have said read from TMDB.
"""

from __future__ import annotations

# ``people.models.Credit.Role`` values, spelled out rather than imported: that
# app imports this one, and two apps never import each other.
CAST = "cast"
CREW = "crew"
CREATOR = "creator"

DIRECTOR_JOB = "Director"
# The TMDB jobs NeoDB counts as having written a title.
WRITER_JOBS = frozenset({"Screenplay", "Writer", "Teleplay", "Story"})
LEAD_ACTORS = 10


def credit_names(subject, *, series: bool = False) -> dict[str, list[str]]:
    """Return the ``director``, ``playwright`` and ``actor`` lists a title carries.

    A list nobody fills is left out. A series names its creators as its
    directors: its crew here is every episode's added up, so its ``Director``
    rows are dozens of episode directors where TMDB, read for the series alone,
    names next to none and the catalogue falls back to the creators.
    """
    rows = list(subject.credits.select_related("person"))
    crew = sorted(
        (row for row in rows if row.role in (CREW, CREATOR)),
        key=lambda row: (-(row.episode_count or 0), row.order),
    )
    directors = [row for row in crew if row.role == CREW and row.job == DIRECTOR_JOB]
    if series:
        directors = [row for row in crew if row.role == CREATOR] or directors
    cast = sorted((row for row in rows if row.role == CAST), key=lambda row: row.order)
    names = {
        "director": _names(directors),
        "playwright": _names(row for row in crew if row.job in WRITER_JOBS),
        "actor": _names(cast)[:LEAD_ACTORS],
    }
    return {field: people for field, people in names.items() if people}


def _names(rows) -> list[str]:
    """Each person's name once, in the order given."""
    return list({row.person_id: row.person.name for row in rows}.values())
