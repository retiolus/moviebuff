"""Turn a Trakt export into entries.

Trakt logs viewings, not titles: everything else is folded onto the titles by Trakt's own number.
"""

from __future__ import annotations

from connectors.trakt_export import (
    COMMENTS_MOVIES,
    COMMENTS_SEASONS,
    COMMENTS_SHOWS,
    HIDDEN,
    HISTORY,
    LISTS,
    RATINGS_EPISODES,
    RATINGS_MOVIES,
    RATINGS_SEASONS,
    RATINGS_SHOWS,
    WATCHLIST,
    TraktExport,
    read_archive,
)
from lists.models import Visibility
from moviebuff.languages import base_language

from . import Entry, Extras, ListDraft, refusing_archives, values
from .ledger import Ledger, Title, Work, crowded, earlier

# The nearest audience that is no wider; "friends" (mutual follows) has no equivalent here.
PRIVACY = {
    "public": Visibility.PUBLIC,
    "link": Visibility.UNLISTED,
    "friends": Visibility.PRIVATE,
    "private": Visibility.PRIVATE,
}

# Bounds a number in the upload is believed within: past them it would overflow its column.
MAX_SEASON = 1000
MAX_EPISODE = 100_000

# Lists here hold whole films and series only.
LISTABLE = {"movie": "movies", "show": "shows"}


def read(fileobj) -> list[Entry] | None:
    """Return one entry per title the export speaks about, or ``None`` if not one."""
    with refusing_archives():
        export = read_archive(fileobj)
    if export is None:
        return None
    titles = _Titles()
    titles.watch(export.of(HISTORY))
    titles.grade(export)
    titles.comment(export)
    titles.intend(export.of(WATCHLIST))
    titles.give_up(export.of(HIDDEN))
    for number, items in export.list_items.items():
        titles.place(str(number), items)
    return titles.entries()


def extras(fileobj) -> Extras:
    """Return the member's own lists, without what they hold, and whether Trakt finished."""
    with refusing_archives():
        export = read_archive(fileobj, names=(LISTS,))
    if export is None:
        return Extras()
    drafts = []
    for row in export.of(LISTS):
        number = _trakt(row)
        if number is None:
            continue
        items = export.list_items.get(number, [])
        drafts.append(
            ListDraft(
                ref=str(number),
                title=values.text(row.get("name")),
                description=values.text(row.get("description")),
                visibility=PRIVACY.get(values.text(row.get("privacy")), Visibility.PRIVATE),
                skipped=sum(1 for item in items if values.text(item.get("type")) not in LISTABLE),
            )
        )
    return Extras(lists=drafts, partial=export.partial)


class _Titles(Ledger):
    """Every title the export names, read off Trakt's own records."""

    def film_of(self, movie) -> Title | None:
        return self.film(_film(movie))

    def show_of(self, show) -> Title | None:
        return self.show(_series(show))

    def season_of(self, show, number) -> Title | None:
        return self.season(_series(show), values.number(number, MAX_SEASON))

    # --- What each file says ------------------------------------------------

    def watch(self, history: list[dict]) -> None:
        busy = crowded(values.day(row.get("watched_at")) for row in history)
        for row in history:
            logged = values.day(row.get("watched_at"))
            day = None if logged in busy else logged
            found = None
            if row.get("type") == "movie":
                play = values.number(row.get("id"), 2**62)
                if play is not None:
                    self.watch_film(_film(values.part(row, "movie")), str(play), day)
                    found = self.film_of(values.part(row, "movie"))
            elif row.get("type") == "episode":
                episode = values.part(row, "episode")
                season = values.number(episode.get("season"), MAX_SEASON)
                number = values.number(episode.get("number"), MAX_EPISODE)
                self.watch_episode(_series(values.part(row, "show")), season, number, day)
                found = self.season_of(values.part(row, "show"), season)
                if found is not None and number is not None and day is None and logged:
                    found.logged[number] = earlier(found.logged, number, logged)
                continue
            if found is not None and day is None and logged is not None:
                found.logged_on = min(filter(None, (found.logged_on, logged)))

    def grade(self, export: TraktExport) -> None:
        for row in export.of(RATINGS_MOVIES):
            self._grade(self.film_of(values.part(row, "movie")), row)
        for row in export.of(RATINGS_SHOWS):
            self._grade(self.show_of(values.part(row, "show")), row)
        for row in export.of(RATINGS_SEASONS):
            season = values.part(row, "season")
            self._grade(self.season_of(values.part(row, "show"), season.get("number")), row)
        for row in export.of(RATINGS_EPISODES):
            episode = values.part(row, "episode")
            self.grade_episode(
                _series(values.part(row, "show")),
                values.number(episode.get("season"), MAX_SEASON),
                values.number(episode.get("number"), MAX_EPISODE),
                values.out_of_ten(row.get("rating")),
            )
            found = self.season_of(values.part(row, "show"), episode.get("season"))
            graded = values.out_of_ten(row.get("rating")) and values.number(
                episode.get("number"), MAX_EPISODE
            )
            rated_on = values.day(row.get("rated_at")) if graded else None
            if found is not None and rated_on and found.rating is None:
                found.rated_on = min(filter(None, (found.rated_on, rated_on)))

    @staticmethod
    def _grade(found, row):
        if found is not None:
            found.grade(values.out_of_ten(row.get("rating")), values.day(row.get("rated_at")))

    def comment(self, export: TraktExport) -> None:
        """Keep each title's latest comment as its review; replies are not about the title."""
        for name, find in (
            (COMMENTS_MOVIES, lambda row: self.film_of(values.part(row, "movie"))),
            (COMMENTS_SHOWS, lambda row: self.show_of(values.part(row, "show"))),
            (
                COMMENTS_SEASONS,
                lambda row: self.season_of(
                    values.part(row, "show"), values.part(row, "season").get("number")
                ),
            ),
        ):
            for row in export.of(name):
                comment = values.part(row, "comment")
                text = values.text(comment.get("comment"))
                if not text or comment.get("parent_id"):
                    continue
                found = find(row)
                if found is not None:
                    found.comment(
                        text,
                        values.text(comment.get("created_at")),
                        spoiler=bool(comment.get("spoiler")),
                        language=base_language(comment.get("language")),
                    )

    def intend(self, watchlist: list[dict]) -> None:
        for row in watchlist:
            kind = row.get("type")
            if kind == "movie":
                found = self.film_of(values.part(row, "movie"))
            elif kind == "show":
                found = self.show_of(values.part(row, "show"))
            elif kind == "season":
                found = self.season_of(
                    values.part(row, "show"), values.part(row, "season").get("number")
                )
            else:
                # An intention here is about a film, a season or a series, not an episode.
                continue
            if found is not None:
                found.intend(values.day(row.get("listed_at")))

    def give_up(self, hidden: list[dict]) -> None:
        """Note the series hidden from progress, which Trakt calls dropping."""
        for row in hidden:
            if row.get("type") == "show":
                found = self.show_of(values.part(row, "show"))
                if found is not None:
                    found.give_up(values.day(row.get("hidden_at")))

    def place(self, ref: str, items: list[dict]) -> None:
        for item in items:
            kind = values.text(item.get("type"))
            if kind not in LISTABLE:
                continue
            work = values.part(item, kind)
            found = self.film_of(work) if kind == "movie" else self.show_of(work)
            if found is None:
                continue
            rank = values.number(item.get("rank"), 2**31) or 0
            found.places.append((ref, rank, values.text(item.get("notes"))))


# --- Reading one record ------------------------------------------------------


def _film(movie) -> Work | None:
    return _work(movie, "tmdb", "imdb")


def _series(show) -> Work | None:
    return _work(show, "tmdb", "imdb", "tvdb")


def _work(record, *providers) -> Work | None:
    number = _trakt(record)
    if number is None:
        return None
    return Work(
        key=str(number),
        title=_title(record),
        year=values.year(record.get("year")),
        ids=_ids(record, *providers),
    )


def _trakt(work) -> int | None:
    return values.number(values.part(work, "ids").get("trakt"), 2**62) or None


def _ids(work, *providers) -> dict:
    ids = values.part(work, "ids")
    found = {}
    for provider in providers:
        value = ids.get(provider)
        if isinstance(value, bool) or not isinstance(value, int | str):
            continue
        if str(value).strip() and len(str(value)) <= 64:
            found[provider] = str(value).strip()
    return found


def _title(work) -> str:
    return values.text(work.get("title"))
