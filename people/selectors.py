"""Reading the credits of a title the way its page lays them out."""

from dataclasses import dataclass, field

from django.utils.translation import gettext_lazy as _

from movies.models import Movie
from tv.models import TvEpisode, TvSeason, TvShow

from .crafts import KEY_CRAFTS, department_label, department_rank, job_label
from .models import Credit

# Which column of a credit names each kind of title, which is also the word the
# address of a title's full credits names it by.
SUBJECT_FIELDS = {Movie: "movie", TvShow: "show", TvSeason: "season", TvEpisode: "episode"}
SUBJECTS = {field: model for model, field in SUBJECT_FIELDS.items()}

# How much of the cast a title's own page shows, in one row that slides
# sideways; the rest is on the page of its full credits.
CAST_SHOWN = 12

# A series is directed by dozens of people over the years: past this many, a
# craft's line says how many more there are, and the full credits list them.
# Three keeps a line to a line or two on a phone.
NAMES_PER_CRAFT = 3


@dataclass
class Named:
    """One person on a craft's line, with the jobs worth spelling out after the name."""

    person: object
    jobs: list[str] = field(default_factory=list)


@dataclass
class Craft:
    key: str
    label: str
    names: list[Named]
    more: int


@dataclass
class CastRow:
    """One row of portraits: a title's cast, or an episode's season cast or guests."""

    label: str
    credits: list[Credit]

    @property
    def shown(self) -> list[Credit]:
        return self.credits[:CAST_SHOWN]

    @property
    def left(self) -> int:
        return max(len(self.credits) - CAST_SHOWN, 0)


@dataclass
class Department:
    label: str
    credits: list[Credit]


@dataclass
class Credits:
    """A title's credits, sorted into what its page shows."""

    kind: str = ""
    subject_id: int = 0
    byline_label: str = ""
    byline: list = field(default_factory=list)
    rows: list[CastRow] = field(default_factory=list)
    crafts: list[Craft] = field(default_factory=list)
    departments: list[Department] = field(default_factory=list)
    crew_count: int = 0

    def __bool__(self):
        return bool(self.byline or self.rows or self.crafts or self.departments)

    @property
    def says_more_than_its_byline(self) -> bool:
        """Whether a section of its own would name anybody the title line does not.

        A film credited with nothing but its director is said whole by "Directed
        by"; a section under it would be a heading over nothing.
        """
        return bool(self.rows or self.crafts or self.crew_count > len(self.byline))

    @property
    def total(self) -> int:
        return sum(len(row.credits) for row in self.rows) + self.crew_count


def credits_of(subject) -> Credits:
    """Return the credits of a film, a series, a season or an episode."""
    kind = SUBJECT_FIELDS[type(subject)]
    rows = list(Credit.objects.filter(**{kind: subject}).select_related("person"))
    crew = [row for row in rows if row.role in (Credit.Role.CREW, Credit.Role.CREATOR)]
    credits = Credits(
        kind=kind,
        subject_id=subject.pk,
        rows=_cast_rows(subject, rows),
        crafts=_crafts(crew),
        departments=_departments(crew),
        crew_count=len(crew),
    )
    if isinstance(subject, TvShow):
        credits.byline_label = _("Created by")
        credits.byline = _people(row for row in crew if row.role == Credit.Role.CREATOR)
    elif not isinstance(subject, TvSeason):
        credits.byline_label = _("Directed by")
        credits.byline = _people(row for row in crew if row.job == "Director")
        # Said under the title already: the craft would only say it twice.
        credits.crafts = [craft for craft in credits.crafts if craft.key != "directing"]
    return credits


def _cast_rows(subject, rows) -> list[CastRow]:
    """The rows of portraits a title shows, each in billing order, empty ones left out.

    TMDB names an episode's guests, never the regulars it shares with the rest of
    its season: those are the season's cast, read off the season and shown first.
    """
    if not isinstance(subject, TvEpisode):
        cast = _billed(row for row in rows if row.role == Credit.Role.CAST)
        return [CastRow(_("Cast"), cast)] if cast else []
    regulars = _billed(
        Credit.objects.filter(season_id=subject.season_id, role=Credit.Role.CAST).select_related(
            "person"
        )
    )
    guests = _billed(row for row in rows if row.role == Credit.Role.GUEST)
    return [
        row
        for row in (CastRow(_("Season cast"), regulars), CastRow(_("Guest stars"), guests))
        if row.credits
    ]


def _billed(rows) -> list[Credit]:
    return sorted(rows, key=lambda row: row.order)


def _people(rows) -> list:
    return list({row.person_id: row.person for row in rows}.values())


def _by_weight(rows):
    """Who did the most of a job first: on a series, the most episodes."""
    return sorted(rows, key=lambda row: (-(row.episode_count or 0), row.order))


def _crafts(crew) -> list[Craft]:
    crafts = []
    for key, label, jobs in KEY_CRAFTS:
        rows = _by_weight(row for row in crew if row.job in jobs)
        named: dict[int, Named] = {}
        for row in rows:
            named.setdefault(row.person_id, Named(row.person)).jobs.append(job_label(row.job))
        # A craft holding a single job needs no word after each name; writing
        # credits a screenplay apart from the novel it adapts.
        if len({row.job for row in rows}) < 2:
            for one in named.values():
                one.jobs = []
        names = list(named.values())
        if names:
            crafts.append(Craft(key, label, names[:NAMES_PER_CRAFT], len(names) - NAMES_PER_CRAFT))
    return crafts


def _departments(crew) -> list[Department]:
    grouped: dict[str, list[Credit]] = {}
    for row in _by_weight(crew):
        grouped.setdefault(row.department, []).append(row)
    return [
        Department(department_label(department), rows)
        for department, rows in sorted(grouped.items(), key=lambda item: department_rank(item[0]))
    ]
