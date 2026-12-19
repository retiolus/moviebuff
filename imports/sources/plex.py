"""Turn what a worker read off a member's Plex into entries; every field is the far side's word.

Without the owner's history, a film played three times is its last viewing, the one Plex dates.
"""

from __future__ import annotations

import json
import re

from . import Entry, values
from .ledger import Ledger, Work

# What a payload may weigh: it is built by a worker under the connector's caps.
MAX_BYTES = 64 * 1024 * 1024

MAX_SEASON = 1000
MAX_EPISODE = 100_000

# Which catalogue numbers a Plex ``Guid`` can carry, in the order a title is named by.
PROVIDERS = ("tmdb", "imdb", "tvdb")

# TheTVDB tells namesakes apart by a year in the title, "V (2009)": TMDB does not.
YEAR_IN_TITLE = re.compile(r"^(?P<title>.+?)\s+\((?P<year>\d{4})\)$")


def read(fileobj) -> list[Entry] | None:
    """Return one entry per title the payload names, or ``None`` if it is not one."""
    payload = _payload(fileobj)
    if payload is None:
        return None
    ledger = Ledger()
    catalogue = payload.get("catalogue")
    catalogue = catalogue if isinstance(catalogue, dict) else {}
    for server in values.rows(payload["servers"]):
        _Server(server, ledger).fold()
    account = payload.get("account")
    if isinstance(account, dict):
        _Account(account, ledger, catalogue).fold()
    # Once every play has landed: an owner's evening is in both the history and the library.
    ledger.forget_crowded_days()
    for item in values.rows(payload.get("watchlist")):
        _intend(ledger, _named(item, catalogue.get(_key(item.get("ratingKey")))))
    return ledger.entries()


def _intend(ledger, item):
    """Put a title of the account's watchlist on the ledger as something to watch.

    It may lack catalogue numbers, so a title of the same name and year already there is the same.
    """
    kind = item.get("type")
    work = _work(item, "")
    if kind not in ("movie", "show") or work is None:
        return
    if kind == "show":
        # A series begun is on its seasons rather than on the series itself.
        begun = [found.work for found in ledger.seasons.values()]
        if any(_same(work, other) for other in begun):
            return
    titles = ledger.films if kind == "movie" else ledger.shows
    found = next((title for title in titles.values() if _same(work, title.work)), None)
    if found is None:
        found = ledger.film(work) if kind == "movie" else ledger.show(work)
    found.watchlist = True


def _same(work, other) -> bool:
    """Whether two names are one title: the same key, or the same name and year."""
    if work.key == other.key:
        return True
    return (work.title.casefold(), work.year) == (other.title.casefold(), other.year)


def _payload(fileobj) -> dict | None:
    try:
        body = fileobj.read(MAX_BYTES + 1)
    except OSError:
        return None
    if len(body) > MAX_BYTES:
        return None
    try:
        payload = json.loads(body)
    except ValueError:
        return None
    if not isinstance(payload, dict) or not isinstance(payload.get("servers"), list):
        return None
    return payload


class _Server:
    """One server's library and history, folded into the member's ledger."""

    def __init__(self, server, ledger):
        self.ledger = ledger
        self.prefix = str(server.get("id") or "")[:64]
        self.movies = values.rows(server.get("movies"))
        self.shows = {_key(row.get("ratingKey")): row for row in values.rows(server.get("shows"))}
        self.episodes = values.rows(server.get("episodes"))
        history = server.get("history")
        self.history = values.rows(history) if isinstance(history, list) else None

    def fold(self):
        plays = self._film_plays()
        for work, copies in self._films().values():
            self._film(work, copies, plays)
        for row in self.history or []:
            if row.get("type") == "episode":
                self._episode(row, values.epoch_day(row.get("viewedAt")))
        for episode in self.episodes:
            if values.number(episode.get("viewCount"), 2**31):
                self._episode(episode, values.epoch_day(episode.get("lastViewedAt")))
            rating = values.out_of_ten(episode.get("userRating"))
            if rating is not None:
                show = self._show_of(episode)
                self.ledger.grade_episode(
                    show,
                    values.number(episode.get("parentIndex"), MAX_SEASON),
                    values.number(episode.get("index"), MAX_EPISODE),
                    rating,
                )
        for show in self.shows.values():
            rating = values.out_of_ten(show.get("userRating"))
            if rating is not None:
                found = self.ledger.show(_work(show, self.prefix))
                if found is not None:
                    found.rating = rating

    def _films(self) -> dict:
        """Group the library's films by title: two copies carry one count, never to be added up."""
        films: dict[str, tuple] = {}
        for movie in self.movies:
            work = _work(movie, self.prefix)
            if work is not None:
                films.setdefault(work.key, (work, []))[1].append(movie)
        return films

    def _film_plays(self) -> dict[str, dict]:
        """Return the owner's plays of each film by its key; one no longer held goes by name."""
        plays: dict[str, dict] = {}
        library = {_key(movie.get("ratingKey")) for movie in self.movies} - {""}
        for row in self.history or []:
            if row.get("type") != "movie":
                continue
            ref = _key(row.get("historyKey")).rsplit("/", 1)[-1]
            if not ref:
                continue
            ref = f"{self.prefix}:h{ref}"
            day = values.epoch_day(row.get("viewedAt"))
            key = _key(row.get("ratingKey"))
            if key in library:
                plays.setdefault(key, {})[ref] = day
                continue
            found = self.ledger.film(_gone(row))
            if found is not None and all(ref != known for known, _seen in found.viewings):
                found.viewings.append((ref, day))
        return plays

    def _film(self, work, copies, plays):
        """Fold one film: its plays, the last one the library counts beyond them, its grade.

        Only the last is dated: an undated viewing beside another is one the site never keeps.
        """
        found = self.ledger.film(work)
        keys = sorted({_key(copy.get("ratingKey")) for copy in copies}, key=_numbered)
        played = {}
        for key in keys:
            played.update(plays.get(key, {}))
        found.viewings.extend(played.items())
        count = max(values.number(copy.get("viewCount"), 2**31) or 0 for copy in copies)
        if count > len(played):
            last = max(
                (day for copy in copies if (day := values.epoch_day(copy.get("lastViewedAt")))),
                default=None,
            )
            if last is not None and last not in played.values():
                found.viewings.append((f"{self.prefix}:{keys[0]}:{last.isoformat()}", last))
            elif last is None and not played:
                found.viewings.append((f"{self.prefix}:{keys[0]}", None))
        rating = next(
            (
                rated
                for copy in copies
                if (rated := values.out_of_ten(copy.get("userRating"))) is not None
            ),
            None,
        )
        if rating is not None:
            found.rating = rating

    def _episode(self, row, day):
        self.ledger.watch_episode(
            self._show_of(row),
            values.number(row.get("parentIndex"), MAX_SEASON),
            values.number(row.get("index"), MAX_EPISODE),
            day,
        )

    def _show_of(self, row) -> Work | None:
        """The series an episode belongs to: its row in the library, or its name."""
        key = (
            _key(row.get("grandparentRatingKey"))
            or _key(row.get("grandparentKey")).rsplit("/", 1)[-1]
        )
        show = self.shows.get(key) if key else None
        if show is not None:
            return _work(show, self.prefix)
        title, year = _titled(values.text(row.get("grandparentTitle")), None)
        key = f"title:{title.casefold()}|{year or ''}"
        return Work(key=key, title=title, year=year) if title else None


class _Account:
    """What the member marked on plex.tv itself; ``catalogue`` maps Plex's ids to numbers."""

    def __init__(self, account, ledger, catalogue):
        self.account = account
        self.ledger = ledger
        self.catalogue = catalogue

    def fold(self):
        for row in values.rows(self.account.get("history")):
            self._watched(row)
        for row in values.rows(self.account.get("ratings")):
            self._graded(row, values.out_of_ten(row.get("rating")), "", False)
        # Newest first, and older grades among them: one only fills a title nothing graded.
        for row in values.rows(self.account.get("reviews")):
            self._graded(
                row,
                values.out_of_ten(row.get("rating")),
                values.text(row.get("message")),
                row.get("spoiler") is True,
                standing=False,
            )

    def _watched(self, row):
        item = values.part(row, "item")
        kind = item.get("type")
        day = values.day(row.get("date"))
        if kind == "movie":
            ref = _key(row.get("id"))
            film = self.ledger.film(self._title(item))
            if ref and film is not None:
                _account_play(film, f"account:{ref}", day)
        elif kind == "episode":
            self.ledger.watch_episode(
                self._series(item),
                values.number(values.part(item, "parent").get("index"), MAX_SEASON),
                values.number(item.get("index"), MAX_EPISODE),
                day,
            )
        elif kind in ("season", "show"):
            found = (
                self.ledger.season(self._series(item), values.number(item.get("index"), MAX_SEASON))
                if kind == "season"
                else self.ledger.show(self._title(item))
            )
            if found is not None:
                found.whole = True
                if day is not None and (found.whole_on is None or day > found.whole_on):
                    found.whole_on = day

    def _graded(self, row, rating, review, spoiler, *, standing=True):
        """Put a grade, and a review but on an episode, on what it was given to.

        A grade not ``standing`` is kept only where no other grade is.
        """
        item = values.part(row, "item")
        kind = item.get("type")
        if kind == "episode":
            series = self._series(item)
            season = values.number(values.part(item, "parent").get("index"), MAX_SEASON)
            number = values.number(item.get("index"), MAX_EPISODE)
            graded = self.ledger.seasons.get((series.key, season)) if series else None
            if standing or graded is None or number not in graded.episode_ratings:
                self.ledger.grade_episode(series, season, number, rating)
            return
        if kind == "movie":
            found = self.ledger.film(self._title(item))
        elif kind == "show":
            found = self.ledger.show(self._title(item))
        elif kind == "season":
            found = self.ledger.season(
                self._series(item), values.number(item.get("index"), MAX_SEASON)
            )
        else:
            return
        if found is None:
            return
        if rating is not None and (standing or found.rating is None):
            found.grade(rating, values.day(row.get("date")))
        if review:
            found.comment(review, values.text(row.get("date")), spoiler=spoiler, language="")

    def _title(self, item) -> Work | None:
        return _work(_named(item, self.catalogue.get(_key(item.get("id")))), "")

    def _series(self, item) -> Work | None:
        series = values.part(item, "grandparent") if item.get("type") == "episode" else None
        if item.get("type") == "season":
            series = values.part(item, "parent") if values.part(item, "parent").get("id") else None
            series = series or values.part(item, "grandparent")
        if not series:
            return None
        return _work(_named(series, self.catalogue.get(_key(series.get("id")))), "")


def _named(item, guids) -> dict:
    """The item with the catalogue numbers Plex's catalogue gave for it, if any."""
    if not isinstance(guids, list) or item.get("Guid"):
        return item
    return {**item, "Guid": guids}


def _gone(row) -> Work | None:
    """Name a film the history names and the library no longer holds."""
    year = values.year(values.text(row.get("originallyAvailableAt"))[:4])
    return _work({**row, "year": year}, "")


def _account_play(film, ref, day) -> None:
    """Add a play of the account's history, unless it is one a server already logged.

    A server's play lands there too: on the same day, or as one the server counts but cannot date.
    """
    served = [i for i, (known, _on) in enumerate(film.viewings) if not known.startswith("account:")]
    if day is not None and any(film.viewings[i][1] == day for i in served):
        return
    undated = next((i for i in served if film.viewings[i][1] is None), None)
    if day is not None and undated is not None:
        film.viewings[undated] = (film.viewings[undated][0], day)
        return
    film.viewings.append((ref, day))


def _numbered(key) -> tuple:
    return (len(key), key)


def _titled(title: str, year: int | None) -> tuple[str, int | None]:
    """Split off the year TheTVDB appends to a title, which stands for a year Plex left out."""
    found = YEAR_IN_TITLE.match(title)
    named = values.year(found["year"]) if found else None
    if named is None:
        return title, year
    return found["title"], year or named


def _work(item, prefix) -> Work | None:
    """Name a title by its catalogue number, else title and year: two servers' copies are one."""
    title, year = _titled(values.text(item.get("title")), values.year(item.get("year")))
    ids = _ids(item.get("Guid"))
    key = next((f"{provider}:{ids[provider]}" for provider in PROVIDERS if provider in ids), "")
    if not key and title:
        key = f"title:{title.casefold()}|{year or ''}"
    return Work(key=key, title=title, year=year, ids=ids) if key else None


def _ids(guids) -> dict:
    found: dict[str, str] = {}
    for guid in guids if isinstance(guids, list) else []:
        spelled = guid.get("id") if isinstance(guid, dict) else None
        if not isinstance(spelled, str) or "://" not in spelled:
            continue
        provider, value = spelled.split("://", 1)
        value = value.strip()
        if provider in PROVIDERS and value and len(value) <= 64:
            found.setdefault(provider, value)
    return found


def _key(value) -> str:
    return values.ident(value)[:64]
