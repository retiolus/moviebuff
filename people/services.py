"""Keeping who made a title: the people TMDB credits on it, and what each did.

The catalogue asks for credits in the same call as everything else about a
title and says what it read (:data:`movies.services.movie_read`,
:data:`tv.services.catalogue.show_read`, :data:`tv.services.catalogue.season_read`); this keeps
them. A title's credits are replaced whole on each read: TMDB's list is the
truth about who worked on it, and a name it drops is a credit it took back.
"""

from functools import reduce
from operator import or_

from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from .crafts import key_rank
from .models import Credit, Person

# Billing goes on far past anybody a reader would look for; a page shows the
# head of it and keeps the rest a click away.
MAX_CAST = 50

# A blockbuster credits a thousand people. The jobs a page names first are
# always kept, and the rest fill up to this.
MAX_CREW = 200


def store_movie_credits(movie, payload) -> None:
    """Replace a film's credits with the ``credits`` section of a TMDB answer."""
    section = _section(payload, "credits")
    if section is None:
        return
    rows = _cast(section.get("cast"), Credit.Role.CAST) + _crew(section.get("crew"))
    _replace(movie, [("movie", movie, rows)])


def store_show_credits(show, payload) -> None:
    """Replace a series' credits: who created it, and everyone across its seasons."""
    section = _section(payload, "aggregate_credits")
    if section is None:
        return
    rows = (
        _creators(payload.get("created_by"))
        + _aggregate_cast(section.get("cast"))
        + _aggregate_crew(section.get("crew"))
    )
    _replace(show, [("show", show, rows)])


def store_season_credits(season, payload) -> None:
    """Replace a season's credits, and those of each episode the same answer carries.

    TMDB lists every episode of a season with its own crew and guests, so one read
    of the season files all of them; an episode it lists without either keeps what
    it had.
    """
    filings = []
    section = _section(payload, "aggregate_credits")
    if section is not None:
        rows = _aggregate_cast(section.get("cast")) + _aggregate_crew(section.get("crew"))
        filings.append(("season", season, rows))
    episodes = {episode.episode_number: episode for episode in season.episodes.all()}
    for entry in _listed(payload.get("episodes") if isinstance(payload, dict) else None):
        episode = episodes.get(entry.get("episode_number"))
        if episode is None or ("crew" not in entry and "guest_stars" not in entry):
            continue
        rows = _cast(entry.get("guest_stars"), Credit.Role.GUEST) + _crew(entry.get("crew"))
        filings.append(("episode", episode, rows))
    if filings:
        _replace(season, filings)


def _section(payload, name):
    """Return a section TMDB was asked for, or ``None`` when the answer has none.

    A call made without it says nothing about the credits, and must not erase the
    ones an earlier call stored.
    """
    section = payload.get(name) if isinstance(payload, dict) else None
    return section if isinstance(section, dict) else None


def _replace(lock, filings) -> None:
    """Write each ``(field, subject, rows)`` filing in place of what it held.

    Nothing is written when TMDB says what is already stored: a film this server
    knows too little about ever looks stale, is read again at every visit, and
    would otherwise rewrite its whole cast each time.

    ``lock`` is the row two readers of the same title would both be writing
    under: held for the length of the write, so two pages opened at once cannot
    interleave their deletes and inserts into one list holding both.
    """
    by_field: dict[str, list] = {}
    for field, subject, _rows in filings:
        by_field.setdefault(field, []).append(subject.pk)
    held = Credit.objects.filter(
        reduce(or_, (Q(**{f"{field}__in": pks}) for field, pks in by_field.items()))
    )
    if _as_stored(held) == _as_read(filings):
        return
    with transaction.atomic():
        # Merged into another film, or gone, since it was read: nothing to file.
        if type(lock).objects.select_for_update().filter(pk=lock.pk).first() is None:
            return
        people = _people(row["person"] for _field, _subject, rows in filings for row in rows)
        held.delete()
        Credit.objects.bulk_create(
            Credit(
                person_id=people[row["person"]["tmdb_id"]],
                role=row["role"],
                job=row["job"],
                department=row["department"],
                character=row["character"],
                order=row["order"],
                episode_count=row["episode_count"],
                **{field: subject},
            )
            for field, subject, rows in filings
            for row in rows
        )


_STORED = ("person__tmdb_id", "role", "job", "department", "character", "order", "episode_count")
_SUBJECTS = ("movie", "show", "season", "episode")


def _as_stored(held) -> set[tuple]:
    """What the credits ``held`` say, in the shape :func:`_as_read` gives an answer."""
    stored = set()
    for row in held.values(*(f"{field}_id" for field in _SUBJECTS), *_STORED):
        field = next(field for field in _SUBJECTS if row[f"{field}_id"] is not None)
        stored.add((field, row[f"{field}_id"], *(row[key] for key in _STORED)))
    return stored


def _as_read(filings) -> set[tuple]:
    return {
        (field, subject.pk, row["person"]["tmdb_id"], row["role"], row["job"], row["department"])
        + (row["character"], row["order"], row["episode_count"])
        for field, subject, rows in filings
        for row in rows
    }


def _people(entries) -> dict[int, int]:
    """Make sure each person credited has a row, and map their TMDB id to it.

    Only somebody new is inserted, and only a changed name or portrait updates a
    row, in TMDB-id order: a person is never locked for nothing. An import files
    several seasons in one transaction, calling TMDB in between, while pages read
    the same actors; a lock on all of them held that long is a deadlock waiting.
    """
    found: dict[int, dict] = {}
    for entry in entries:
        known = found.setdefault(entry["tmdb_id"], dict(entry))
        for key, value in entry.items():
            known[key] = known[key] or value
    if not found:
        return {}
    stored = {
        tmdb_id: (pk, (name, profile))
        for tmdb_id, pk, name, profile in Person.objects.filter(tmdb_id__in=found).values_list(
            "tmdb_id", "pk", "name", "tmdb_profile_path"
        )
    }
    Person.objects.bulk_create(
        [
            Person(
                tmdb_id=tmdb_id,
                name=entry["name"],
                tmdb_profile_path=entry["profile_path"],
                known_for_department=entry["known_for_department"],
            )
            for tmdb_id, entry in sorted(found.items())
            if tmdb_id not in stored
        ],
        ignore_conflicts=True,
    )
    # What a person is known for is read from their own page as well, and a list
    # of creators does not say: an answer that leaves it out keeps it.
    now = timezone.now()
    changed = [
        Person(pk=stored[tmdb_id][0], name=entry["name"], tmdb_profile_path=entry["profile_path"])
        for tmdb_id, entry in sorted(found.items())
        if tmdb_id in stored and stored[tmdb_id][1] != (entry["name"], entry["profile_path"])
    ]
    for person in changed:
        person.updated_at = now
    Person.objects.bulk_update(changed, ["name", "tmdb_profile_path", "updated_at"])
    return dict(Person.objects.filter(tmdb_id__in=found).values_list("tmdb_id", "pk"))


def _listed(value) -> list[dict]:
    return [entry for entry in value if isinstance(entry, dict)] if isinstance(value, list) else []


def _text(value, limit) -> str:
    return value.strip()[:limit] if isinstance(value, str) else ""


def _number(value):
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _count(value):
    """A position or a number of episodes: never below nought, which the column refuses."""
    number = _number(value)
    return number if number is None or number >= 0 else None


def _person(entry):
    """Return who a TMDB credit names, or ``None`` when it names nobody usable."""
    tmdb_id = _number(entry.get("id"))
    name = _text(entry.get("name"), 255)
    if tmdb_id is None or not name:
        return None
    return {
        "tmdb_id": tmdb_id,
        "name": name,
        "profile_path": _text(entry.get("profile_path"), 255),
        "known_for_department": _text(entry.get("known_for_department"), 40),
    }


def _row(person, role, *, job="", department="", character="", order=0, episode_count=None):
    return {
        "person": person,
        "role": role,
        "job": job,
        "department": department,
        "character": character,
        "order": order,
        "episode_count": episode_count,
    }


def _joined(characters) -> str:
    """One credit's characters as a single line: an actor in two parts is one actor."""
    return " / ".join(dict.fromkeys(name for name in characters if name))[:500]


def _cast(entries, role) -> list[dict]:
    """A film's cast or an episode's guests, one row per person, in billing order."""
    rows: dict[int, dict] = {}
    characters: dict[int, list[str]] = {}
    for position, entry in enumerate(_listed(entries)):
        person = _person(entry)
        if person is None:
            continue
        order = _count(entry.get("order"))
        row = rows.setdefault(
            person["tmdb_id"], _row(person, role, order=position if order is None else order)
        )
        characters.setdefault(person["tmdb_id"], []).append(_text(entry.get("character"), 500))
        row["order"] = min(row["order"], position if order is None else order)
    for tmdb_id, row in rows.items():
        row["character"] = _joined(characters[tmdb_id])
    return sorted(rows.values(), key=lambda row: row["order"])[:MAX_CAST]


def _aggregate_cast(entries) -> list[dict]:
    """A series' or a season's cast, each actor once, with the parts they played most."""
    rows = []
    listed = set()
    for position, entry in enumerate(_listed(entries)):
        person = _person(entry)
        if person is None or person["tmdb_id"] in listed:
            continue
        listed.add(person["tmdb_id"])
        roles = sorted(
            _listed(entry.get("roles")),
            key=lambda part: -(_number(part.get("episode_count")) or 0),
        )
        order = _count(entry.get("order"))
        rows.append(
            _row(
                person,
                Credit.Role.CAST,
                character=_joined(_text(part.get("character"), 500) for part in roles),
                order=position if order is None else order,
                episode_count=_count(entry.get("total_episode_count")),
            )
        )
    # TMDB's own order puts a voice heard once among the leads; who is in most of
    # the episodes is who the series is about.
    rows.sort(key=lambda row: (-(row["episode_count"] or 0), row["order"]))
    for rank, row in enumerate(rows):
        row["order"] = rank
    return rows[:MAX_CAST]


def _crew(entries) -> list[dict]:
    """A film's or an episode's crew, one row per person and job."""
    rows: dict[tuple[int, str], dict] = {}
    for position, entry in enumerate(_listed(entries)):
        person = _person(entry)
        job = _text(entry.get("job"), 100)
        if person is None or not job:
            continue
        rows.setdefault(
            (person["tmdb_id"], job),
            _row(
                person,
                Credit.Role.CREW,
                job=job,
                department=_text(entry.get("department"), 40),
                order=position,
            ),
        )
    return _ranked_crew(rows.values(), key=lambda row: row["order"])


def _aggregate_crew(entries) -> list[dict]:
    """A series' or a season's crew, one row per person and job, with its episodes."""
    rows: dict[tuple[int, str], dict] = {}
    for position, entry in enumerate(_listed(entries)):
        person = _person(entry)
        if person is None:
            continue
        for part in _listed(entry.get("jobs")):
            job = _text(part.get("job"), 100)
            if not job:
                continue
            rows.setdefault(
                (person["tmdb_id"], job),
                _row(
                    person,
                    Credit.Role.CREW,
                    job=job,
                    department=_text(entry.get("department"), 40),
                    order=position,
                    episode_count=_count(part.get("episode_count")),
                ),
            )
    return _ranked_crew(rows.values(), key=lambda row: (-(row["episode_count"] or 0), row["order"]))


def _ranked_crew(rows, *, key) -> list[dict]:
    """Keep the jobs a page names first, then fill up with the others."""
    return sorted(rows, key=lambda row: (key_rank(row["job"]), key(row)))[:MAX_CREW]


def _creators(entries) -> list[dict]:
    rows = []
    for position, entry in enumerate(_listed(entries)):
        person = _person(entry)
        if person is not None and all(
            row["person"]["tmdb_id"] != person["tmdb_id"] for row in rows
        ):
            rows.append(
                _row(
                    person, Credit.Role.CREATOR, job="Creator", department="Creator", order=position
                )
            )
    return rows
