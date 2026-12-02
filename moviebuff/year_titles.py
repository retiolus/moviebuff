"""What stands out among a year's titles: the films at either end, and how they were graded."""

from __future__ import annotations

from moviebuff.shelves import GRADE_STEPS, grade_step
from moviebuff.year_review import Year

# How many posters a step of grade shows before its bar says the rest.
POSTERS_PER_GRADE = 5


def _ends(films, measure) -> tuple[object, object] | None:
    """The film with the least and the most of ``measure``, if they are two films."""
    measured = [movie for movie in films if measure(movie) is not None]
    if len(measured) < 2:
        return None
    # Ties read by title, so the same year names the same film every time.
    ordered = sorted(measured, key=lambda movie: (measure(movie), movie.display_title.casefold()))
    return ordered[0], ordered[-1]


def extremes(read: Year) -> list[dict]:
    """The year's longest and shortest film, oldest and newest, least and best known on TMDB.

    A pair is left out when fewer than two films say anything about it.
    """
    films = [movie for movie, _ in read.films]
    drawn = []
    for low, high, measure in (
        ("shortest", "longest", lambda movie: movie.runtime_minutes),
        ("oldest", "newest", lambda movie: movie.release_date),
        ("least_known", "best_known", lambda movie: movie.tmdb_vote_count),
    ):
        ends = _ends(films, measure)
        if ends:
            drawn += [_end(high, ends[1]), _end(low, ends[0])]
    return drawn


def _end(which: str, movie) -> dict:
    hours, minutes = divmod(movie.runtime_minutes or 0, 60)
    released = movie.release_date.year if movie.release_date else None
    return {"which": which, "title": movie, "hours": hours, "minutes": minutes, "year": released}


def stars(grade: float) -> str:
    """A grade as the stars that draw it, a half one included."""
    return "★" * int(grade) + ("½" if grade % 1 else "")


def grade_rows(graded: list[dict]) -> list[dict]:
    """How many titles were given each step of grade, from the highest given to the lowest.

    A step between them that nobody was given is kept.
    """
    by_step: dict[float, list] = {}
    for row in graded:
        by_step.setdefault(grade_step(row["mine"]), []).append(row)
    if not by_step:
        return []
    most = max(len(rows) for rows in by_step.values())
    steps = [step for step in GRADE_STEPS if min(by_step) <= step <= max(by_step)]
    drawn = []
    for step in steps:
        rows = sorted(
            by_step.get(step, []),
            key=lambda row: (-(row["title"].tmdb_vote_count or 0), row["title"].display_title),
        )
        drawn.append(
            {
                "step": step,
                "stars": stars(step),
                "count": len(rows),
                "shown": rows[:POSTERS_PER_GRADE],
                "width": round(100 * len(rows) / most, 1),
                "top": len(rows) == most,
            }
        )
    return drawn
