"""Name who made a title the way a catalogue peer files its people.

NeoDB schema-checks these as lists of strings: one richer entry fails the whole document.
"""

from __future__ import annotations

# ``people.models.Credit.Role`` values, spelled out rather than imported: that app imports this
# one, and two apps never import each other.
CAST = "cast"
CREW = "crew"
CREATOR = "creator"

DIRECTOR_JOB = "Director"
# The TMDB jobs NeoDB counts as having written a title.
WRITER_JOBS = frozenset({"Screenplay", "Writer", "Teleplay", "Story"})
LEAD_ACTORS = 10


def credit_names(subject, *, series: bool = False) -> dict[str, list[str]]:
    """Return the ``director``, ``playwright`` and ``actor`` lists a title carries, if filled.

    A series' directors are its creators: its ``Director`` rows are dozens of episode directors.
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
