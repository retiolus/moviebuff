"""Read queries over the TV catalogue, identity and tracking."""

from __future__ import annotations

import datetime
from dataclasses import dataclass
from statistics import fmean

from django.db.models import Count, F, Max, Q
from django.db.models.functions import Coalesce
from django.utils import timezone

from fedi.audience import OPEN_VISIBILITIES, PUBLIC_AUDIENCE
from fedi.services.accounts import without_removed
from fedi.services.blocks import unseen_by
from fedi.services.tv import episode_code, rated_or_reviewed
from moviebuff.catalogues import SOURCE_PEER
from moviebuff.shelf_rows import asks_before_retracting
from moviebuff.viewing_dates import NEWEST_FIRST, OLDEST_FIRST, day_in, last_moment_of, recency
from moviebuff.viewings import grade_holder
from moviebuff.visibility import narrowed, readable

from .airing import Aired, aired_by, seasons_started
from .models import (
    PROVIDER_TMDB,
    PROVIDER_TMDB_EPISODE,
    TMDB_AIRED,
    FediRemoteTvReview,
    TvEpisode,
    TvExternalId,
    TvProgress,
    TvSeason,
    TvShow,
    TvSourceNumbering,
    TvWatch,
    TvWatchlist,
    TvWatchSession,
    subject_field,
)


@dataclass(frozen=True)
class Positional:
    """A subject named only by its place in a source's numbering: the last resort."""

    show: TvShow
    ordering_scheme: str
    season_number: int
    episode_number: int


def resolve_subject(provider=None, value=None, *, positional=None, believe_peers: bool = True):
    """Return the canonical TV subject an external reference names, or ``None``.

    An external id is tried before a position in a numbering a source may renumber. No network.
    """
    subject = _from_external_id(provider, value, believe_peers=believe_peers)
    if subject is not None:
        return subject
    if positional is not None:
        return _from_positional(positional)
    return None


def _from_external_id(provider, value, *, believe_peers=True):
    if not provider or value in (None, ""):
        return None
    value = str(value)
    if provider == PROVIDER_TMDB:
        return _by_int(TvShow.objects, "tmdb_id", value)
    if provider == PROVIDER_TMDB_EPISODE:
        return _by_int(TvEpisode.objects, "tmdb_episode_id", value)
    externals = TvExternalId.objects.filter(provider=provider, value=value)
    if not believe_peers:
        externals = externals.exclude(source=SOURCE_PEER)
    external = externals.select_related("show", "season", "episode").first()
    return external.subject if external is not None else None


def _by_int(manager, field, value):
    try:
        number = int(value)
    except (TypeError, ValueError):
        return None
    return manager.filter(**{field: number}).first()


def _from_positional(positional):
    # The only path without a uniqueness guard: ``.first()`` under the model's ordering breaks ties.
    match = (
        TvSourceNumbering.objects.filter(
            episode__season__show=positional.show,
            ordering_scheme=positional.ordering_scheme,
            season_number=positional.season_number,
            episode_number=positional.episode_number,
        )
        .select_related("episode")
        .first()
    )
    if match is not None:
        return match.episode
    # The canonical scheme has no numbering row: its numbers are the episode's own.
    if positional.ordering_scheme == TMDB_AIRED:
        return TvEpisode.objects.filter(
            season__show=positional.show,
            season__season_number=positional.season_number,
            episode_number=positional.episode_number,
        ).first()
    return None


def progress_state(user, subject):
    """Return how far the member has got through a show or a season, or ``None``.

    An episode has neither axis, so it answers ``None`` rather than raising.
    """
    if not user.is_authenticated or isinstance(subject, TvEpisode):
        return None
    field = subject_field(subject)
    return (
        TvProgress.objects.live()
        .filter(user=user, **{field: subject})
        .values_list("state", flat=True)
        .first()
    )


def in_watchlist(user, subject) -> bool:
    """Whether the member means to watch this show or season.

    Independent of :func:`progress_state`: a series watched to the end can be listed to rewatch.
    """
    if not user.is_authenticated or isinstance(subject, TvEpisode):
        return False
    field = subject_field(subject)
    return TvWatchlist.objects.live().filter(user=user, **{field: subject}).exists()


def watchlist_entry(user, subject):
    """Return the live list entry, or ``None`` — the row :func:`in_watchlist` counts."""
    if not user.is_authenticated or isinstance(subject, TvEpisode):
        return None
    field = subject_field(subject)
    return TvWatchlist.objects.live().filter(user=user, **{field: subject}).first()


def watchlist_covers(user, subject) -> list[TvWatchlist]:
    """The live entries listing ``subject`` from the other level, in season order.

    A season is listed through its series; a series through each of its seasons listed.
    """
    if not user.is_authenticated:
        return []
    entries = TvWatchlist.objects.live().filter(user=user)
    if isinstance(subject, TvSeason):
        return list(entries.filter(show_id=subject.show_id))
    if isinstance(subject, TvShow):
        return list(
            entries.filter(season__show=subject)
            .select_related("season")
            .order_by("season__season_number")
        )
    return []


def progress_entry(user, subject):
    """Return the live standing row, or ``None`` — what :func:`progress_state` reads."""
    if not user.is_authenticated or isinstance(subject, TvEpisode):
        return None
    field = subject_field(subject)
    return TvProgress.objects.live().filter(user=user, **{field: subject}).first()


def shelf_subjects(user, shelf_state, visible: tuple[str, ...] | None = None):
    """The subjects currently on one of a member's shelves, innermost first.

    Where the member stands, never how they got there: the history is the note stream's business.
    """
    if shelf_state == "watchlist":
        rows = TvWatchlist.objects.live().filter(user=user)
    else:
        rows = TvProgress.objects.live().filter(user=user, state=shelf_state)
    rows = narrowed(rows, visible).select_related("show", "season", "season__show")
    return [row.subject for row in rows if row.subject is not None]


def logged_watch(subject, user):
    """Return the viewing the interface treats as this member's log of subject.

    The one holding the subject's rating and review, else the first, as for a movie.
    """
    return grade_holder(TvWatch.objects.filter(user=user, **{subject_field(subject): subject}))


def watch_diary(subject, user):
    """Return everything a member logged about subject, most recent first."""
    field = subject_field(subject)
    return TvWatch.objects.filter(user=user, **{field: subject})


def _under(subject, *, on="", episodes=True):
    """The filter reaching a subject and everything below it, on a given column path.

    ``on`` is the prefix a table names its subject through (``"ticks__"`` for a run).
    """
    if isinstance(subject, TvEpisode):
        return Q(**{f"{on}episode": subject}) if episodes else None
    if isinstance(subject, TvSeason):
        under = Q(**{f"{on}season": subject})
        return under | Q(**{f"{on}episode__season": subject}) if episodes else under
    under = Q(**{f"{on}show": subject}) | Q(**{f"{on}season__show": subject})
    return under | Q(**{f"{on}episode__season__show": subject}) if episodes else under


def _entry_label(subject):
    """How a row names the thing it is about, read from a page one level up."""
    if isinstance(subject, TvEpisode):
        return episode_code(subject.season.season_number, subject.episode_number)
    if isinstance(subject, TvSeason):
        return subject.display_name or f"Season {subject.season_number}"
    return subject.display_title


def _row(kind, entry, subject, when, *, page=None, **extra):
    """One thing that happened, said in the terms a page can draw and act on.

    A row names itself only where it is not the page it is drawn on.
    """
    level = subject.__class__.__name__.removeprefix("Tv").lower()
    row = {
        "kind": kind,
        "id": entry.pk,
        "level": level,
        "label": "" if subject == page else _entry_label(subject),
        "url": subject.get_absolute_url(),
        # A control aims at the row's own subject, never the page's: they differ for rows drawn from
        # below.
        "action_level": level,
        "action_id": subject.pk,
        "when": when,
        # What the row shows: a viewing's own day, else the moment of the gesture.
        "day": extra.pop("day", when),
        "rating": None,
        "review": "",
        "note_url": getattr(entry, "ap_object_id", ""),
        # When the member took this back: the shelf ignores it, the history shows it, its post is
        # still out there.
        "removed": getattr(entry, "removed_at", None),
        # Whether taking this back is a question: an old gesture whose post is still read needs a
        # confirmation.
        "asks": asks_before_retracting(entry),
        "children": [],
    }
    row.update(extra)
    return row


def subject_history(subject, user):
    """Return everything ``user`` did about ``subject`` or anything under it.

    Gestures, not writes: ticks inside a run or swept in by a viewing fold into their row.
    """
    if not user.is_authenticated:
        return []
    rows = []
    # The history shows a viewing the member took back; see moviebuff.shelf_rows.
    in_scope = {entry.pk for entry in TvWatch.all_viewings.filter(_under(subject), user=user)}
    folded_into, run_ticks, swept_ticks = _folded_ticks(subject, user, in_scope)

    for entry in TvWatch.all_viewings.filter(_under(subject), user=user).select_related(
        "show", "season", "season__show", "episode", "episode__season", "activity"
    ):
        if entry.pk in folded_into:
            continue
        rows.append(
            _row(
                "watch",
                entry,
                entry.subject,
                entry.watched_date,
                page=subject,
                day=entry.watched_day,
                precision=entry.watched_precision,
                state=_viewing_badge(entry),
                rating=entry.rating,
                review=entry.review,
                children=_tick_rows(swept_ticks.get(entry.pk, [])),
            )
        )

    for run in (
        TvWatchSession.objects.filter(_under(subject, on="ticks__"), user=user)
        .distinct()
        .select_related("show", "season", "episode", "episode__season")
    ):
        here = run_ticks.get(run.pk, [])
        # What the run did on this page: a run reaching a second season is named by the page below
        # its own subject.
        drawn = _within(subject, run.subject)
        rows.append(
            _row(
                "session",
                run,
                drawn,
                run.last_tick_at,
                page=subject,
                state=_run_state(user, run),
                children=_tick_rows(_beyond(here, drawn)),
            )
        )

    containers = _under(subject, episodes=False)
    if containers is not None:
        # A count-made standing is nobody's gesture and publishes nothing; a Delete on it would be
        # rewritten.
        for entry in (
            TvProgress.objects.filter(containers, user=user)
            .exclude(derived=True, ap_object_id="")
            .select_related("show", "season", "season__show")
        ):
            rows.append(
                _row(
                    "progress",
                    entry,
                    entry.subject,
                    entry.updated_at,
                    page=subject,
                    state=entry.state,
                    # Only a standing the member typed is theirs to take back
                    # (``progress_is_typed``).
                    typed=not entry.derived,
                )
            )
        for entry in TvWatchlist.objects.filter(containers, user=user).select_related(
            "show", "season", "season__show"
        ):
            rows.append(
                _row(
                    "watchlist",
                    entry,
                    entry.subject,
                    entry.added_date,
                    page=subject,
                    state="watchlist",
                )
            )

    # Newest first; the rest of the key breaks ties so the order is stable.
    rows.sort(key=lambda row: (recency(row["when"]), row["kind"], row["id"]), reverse=True)
    return rows


def published_as(viewing) -> str:
    """Whether a viewing's post went out as a rating or a review, read off that post.

    ``""`` for a viewing, and for one with no post standing.
    """
    said = viewing.activity.payload.get("object") if viewing.activity else None
    return rated_or_reviewed(said) if isinstance(said, dict) else ""


def _viewing_badge(entry) -> str:
    """The badge a viewing's row wears: the one its post wears in a feed."""
    return published_as(entry) or TvProgress.WATCHED


def _speaks(tick) -> bool:
    """Whether a tick carries a note of its own that the member has not taken down."""
    return tick.activity is not None and tick.activity.deleted_at is None


def _folded_ticks(subject, user, in_scope):
    """Work out which episode viewings belong to a row above them, and to which.

    A tick folds into its run or sweeping viewing; a graded, reviewed or noted one keeps its row.
    """
    ticks = (
        TvWatch.objects.filter(_under(subject), user=user, episode__isnull=False)
        .select_related("episode", "episode__season", "activity")
        .order_by(*OLDEST_FIRST)
    )
    run_ticks, swept_ticks, folded_into = {}, {}, set()
    for tick in ticks:
        # Grading or reviewing an episode is a gesture about it: it keeps its row.
        if tick.rating is not None or tick.review:
            continue
        if tick.session_id:
            run_ticks.setdefault(tick.session_id, []).append(tick)
        elif tick.swept_by_id and tick.swept_by_id in in_scope and not _speaks(tick):
            swept_ticks.setdefault(tick.swept_by_id, []).append(tick)
        else:
            # Folded into a gesture this page cannot draw (a season's viewing, seen from the
            # episode): keep it.
            continue
        folded_into.add(tick.pk)
    return folded_into, run_ticks, swept_ticks


def _within(page, subject):
    """Return whichever of the two is the narrower, so a history never points a reader upward."""
    depth = {TvShow: 0, TvSeason: 1, TvEpisode: 2}
    return subject if depth[type(subject)] >= depth[type(page)] else page


def _run_state(user, run):
    """The badge a run wears: what it actually reached, not a flat "watched"."""
    subject = run.subject
    if isinstance(subject, TvEpisode):
        return TvProgress.WATCHED
    field = subject_field(subject)
    return (
        TvProgress.objects.live()
        .filter(user=user, **{field: subject})
        .values_list("state", flat=True)
        .first()
        or TvProgress.WATCHING
    )


def session_episodes(session):
    """The episodes a run covered, in airing order, as season/number pairs."""
    return list(
        session.ticks.order_by(
            "episode__season__season_number", "episode__episode_number"
        ).values_list("episode__season__season_number", "episode__episode_number")
    )


def _beyond(ticks, drawn):
    """The episodes a run's fold has left to say, once the row has said its own.

    A run of one episode is drawn as that episode: the fold would repeat the row.
    """
    if isinstance(drawn, TvEpisode) and [tick.episode_id for tick in ticks] == [drawn.pk]:
        return []
    return ticks


def _tick_rows(ticks):
    """The episodes folded under a row, as the little the disclosure draws."""
    return [
        {
            "label": _entry_label(tick.episode),
            "name": tick.episode.display_name,
            "url": tick.episode.get_absolute_url(),
            "id": tick.pk,
            "when": tick.watched_date,
        }
        for tick in ticks
    ]


def subject_reviews(subject, *, viewer, exclude_user=None):
    """Return members' logged reviews of subject that ``viewer`` may read, most recent first.

    None by an account kept from ``viewer`` (:func:`fedi.services.blocks.unseen_by`).
    """
    field = subject_field(subject)
    reviews = (
        unseen_by(
            TvWatch.objects.filter(readable(viewer), **{field: subject}),
            viewer,
            "user__fediactor__actor_id",
        )
        .exclude(review="")
        .select_related("user", "user__userprofile", "activity")
    )
    if exclude_user is not None:
        reviews = reviews.exclude(user=exclude_user)
    return reviews


def episode_logs(user, season):
    """Map each episode of a season to the member's representative log of it, in one query.

    A graded or reviewed viewing wins over a bare one, as in :func:`logged_watch`.
    """
    if not user.is_authenticated:
        return {}
    best = {}
    for watch in TvWatch.objects.filter(user=user, episode__season=season).order_by(*NEWEST_FIRST):
        if _outranks(watch, best.get(watch.episode_id)):
            best[watch.episode_id] = watch
    return best


def _outranks(candidate, current):
    """Say whether a viewing should represent its episode over the one held.

    Rows come newest first, so the first to fill a slot is the most recent.
    """
    if current is None:
        return True
    return (
        current.rating is None
        and not current.review
        and (candidate.rating is not None or bool(candidate.review))
    )


# Ratings fold up the tree: a grade at a level beats those below; a level nobody graded is the
# mean of the levels directly under it, so a long season does not outvote a short one.


def _graded_rows(queryset, *, grader, recency):
    """One row per grader and per thing graded, the most recent, with its place.

    Deduplicated in Python to keep a series at one query; rows without a date sort last.
    """
    rows = (
        queryset.filter(rating__isnull=False)
        .annotate(
            show_of=Coalesce("show_id", "season__show_id", "episode__season__show_id"),
            season_of=Coalesce("season_id", "episode__season_id"),
        )
        .values(grader, "show_of", "season_of", "episode_id", "rating", *recency)
        .order_by(*(F(field).desc(nulls_last=True) for field in recency))
    )
    seen, picked = set(), []
    for row in rows:
        key = (row[grader], row["show_of"], row["season_of"], row["episode_id"])
        if key in seen:
            continue
        seen.add(key)
        picked.append(row)
    return picked


def _episode_values(rows, grader):
    """``{grader: value}`` for an episode — the leaf, so nothing to fold."""
    return {row[grader]: row["rating"] for row in rows}


def _season_values(rows, grader):
    """``{grader: value}`` for one season: their grade for it, else its episodes'."""
    direct, episodes = {}, {}
    for row in rows:
        if row["episode_id"] is None:
            direct[row[grader]] = row["rating"]
        else:
            episodes.setdefault(row[grader], []).append(row["rating"])
    return {
        who: direct[who] if who in direct else fmean(episodes[who])
        for who in set(direct) | set(episodes)
    }


def _show_values(rows, grader):
    """``{grader: value}`` for one series: their grade for it, else its seasons'.

    Seasons weigh alike; each is their grade or the mean of the episodes they graded in it.
    """
    direct, said_of_season, episodes = {}, {}, {}
    for row in rows:
        if row["episode_id"] is not None:
            episodes.setdefault((row[grader], row["season_of"]), []).append(row["rating"])
        elif row["season_of"] is not None:
            said_of_season[(row[grader], row["season_of"])] = row["rating"]
        else:
            direct[row[grader]] = row["rating"]

    seasons = {}
    for (who, season), grades in episodes.items():
        seasons.setdefault(who, {})[season] = fmean(grades)
    # Applied second: a season graded outright keeps its grade over its episodes'.
    for (who, season), grade in said_of_season.items():
        seasons.setdefault(who, {})[season] = grade

    return {
        who: direct[who] if who in direct else fmean(seasons[who].values())
        for who in set(direct) | set(seasons)
    }


def _values_per_grader(queryset, subject, *, grader, recency):
    """``{grader: value}`` for one subject, each folded up that grader's own tree."""
    if isinstance(subject, TvEpisode):
        rows = _graded_rows(queryset.filter(episode=subject), grader=grader, recency=recency)
        return _episode_values(rows, grader)
    if isinstance(subject, TvSeason):
        rows = _graded_rows(
            queryset.filter(Q(season=subject) | Q(episode__season=subject)),
            grader=grader,
            recency=recency,
        )
        return _season_values(rows, grader)
    rows = _graded_rows(
        queryset.filter(
            Q(show=subject) | Q(season__show=subject) | Q(episode__season__show=subject)
        ).exclude(
            # A special is not one of the seasons a series is made of: it must not weigh like one.
            Q(season__season_number=0) | Q(episode__season__season_number=0)
        ),
        grader=grader,
        recency=recency,
    )
    return _show_values(rows, grader)


def _average(values):
    """The figure a page shows, and how many graders stand behind it."""
    values = [value for value in values if value is not None]
    return (fmean(values) if values else None), len(values)


def member_rating(subject):
    """Return what members here gave ``subject``, and how many gave a grade.

    One value per member, folded up their own tree. Only grades anyone may read count, as on a film.
    """
    return _average(
        _values_per_grader(
            # None by a member the moderators keep away, as in the peers' figure.
            unseen_by(
                TvWatch.objects.filter(visibility__in=OPEN_VISIBILITIES),
                None,
                "user__fediactor__actor_id",
                widely=True,
            ),
            subject,
            grader="user_id",
            recency=("watched_date", "pk"),
        ).values()
    )


def remote_rating(subject):
    """Return what accounts elsewhere gave ``subject``, and how many gave a grade.

    The same measurement as :func:`member_rating`, over what reached this server.
    """
    return _average(
        _values_per_grader(
            # Public grades only, none from a server kept away, as on a film's page.
            unseen_by(
                without_removed(
                    FediRemoteTvReview.objects.filter(audience=PUBLIC_AUDIENCE),
                    "ap_id",
                    as_minted=True,
                ),
                None,
                "remote_actor__id",
                widely=True,
            ),
            subject,
            grader="remote_actor_id",
            recency=("published", "pk"),
        ).values()
    )


def own_rating(user, subject):
    """Return one member's own grade for a subject, folded up their own tree.

    The card's "Your rating": it must agree with the poster card and the public figure.
    """
    if not user.is_authenticated:
        return None
    return _values_per_grader(
        TvWatch.objects.filter(user=user),
        subject,
        grader="user_id",
        recency=("watched_date", "pk"),
    ).get(user.pk)


def member_ratings(user, show_ids, visible: tuple[str, ...] | None = None):
    """Map each show to the grade one member gave it, folded up their own tree.

    :func:`member_rating` for a whole shelf in one query; ``visible`` filters the visibilities.
    """
    if not show_ids:
        return {}
    rows = _graded_rows(
        narrowed(TvWatch.objects.filter(user=user), visible)
        .filter(
            Q(show_id__in=show_ids)
            | Q(season__show_id__in=show_ids)
            | Q(episode__season__show_id__in=show_ids)
        )
        # Specials left out, as on the series' own page: see _values_per_grader.
        .exclude(Q(season__season_number=0) | Q(episode__season__season_number=0)),
        grader="user_id",
        recency=("watched_date", "pk"),
    )
    per_show = {}
    for row in rows:
        per_show.setdefault(row["show_of"], []).append(row)
    grades = {}
    for show_id, show_rows in per_show.items():
        value = _show_values(show_rows, "user_id").get(user.pk)
        if value is not None:
            grades[show_id] = value
    return grades


def others_show_grades(user, show_ids) -> dict[int, tuple[float, int]]:
    """Map each show to the sum and count of everybody else's grades, local and remote.

    One per account, folded, specials out, readable only, none ``user`` or moderators keep away.
    """
    if not show_ids:
        return {}
    under = (
        Q(show_id__in=show_ids)
        | Q(season__show_id__in=show_ids)
        | Q(episode__season__show_id__in=show_ids)
    )
    specials = Q(season__season_number=0) | Q(episode__season__season_number=0)
    local = unseen_by(
        TvWatch.objects.filter(under, visibility__in=OPEN_VISIBILITIES).exclude(user=user),
        user,
        "user__fediactor__actor_id",
        widely=True,
    ).exclude(specials)
    remote = unseen_by(
        without_removed(
            FediRemoteTvReview.objects.filter(under, audience=PUBLIC_AUDIENCE),
            "ap_id",
            as_minted=True,
        ),
        user,
        "remote_actor__id",
        widely=True,
    ).exclude(specials)
    totals: dict[int, tuple[float, int]] = {}
    for queryset, grader, newest in (
        (local, "user_id", ("watched_date", "pk")),
        (remote, "remote_actor_id", ("published", "pk")),
    ):
        per_show = {}
        for row in _graded_rows(queryset, grader=grader, recency=newest):
            per_show.setdefault(row["show_of"], []).append(row)
        for show_id, rows in per_show.items():
            values = list(_show_values(rows, grader).values())
            total, count = totals.get(show_id, (0.0, 0))
            totals[show_id] = (total + sum(values), count + len(values))
    return totals


def watched_moments(user, show_ids) -> dict[tuple[str, int], datetime.date]:
    """Map each series and season the member's word puts behind them to the day it speaks for.

    Keyed ``("show", id)`` and ``("season", id)``; a season without its own word takes the show's.
    """
    show_ids = list(show_ids)
    if not user.is_authenticated or not show_ids:
        return {}
    on_shows = Q(show_id__in=show_ids) | Q(season__show_id__in=show_ids)
    standings = {
        _level_key(show_id, season_id): (state, derived, updated_at)
        for show_id, season_id, state, derived, updated_at in TvProgress.objects.live()
        .filter(on_shows, user=user)
        .values_list("show_id", "season_id", "state", "derived", "updated_at")
    }
    latest = {}
    for show_id, season_id, *dated in (
        TvWatch.objects.filter(on_shows, user=user, watched_date__isnull=False)
        .order_by(*NEWEST_FIRST)
        .values_list("show_id", "season_id", "watched_date", "watched_precision", "watched_zone")
    ):
        latest.setdefault(_level_key(show_id, season_id), dated)
    days = {}
    for key, (state, _derived, updated_at) in standings.items():
        if state != TvProgress.WATCHED:
            continue
        # The picker files a viewing on any save: only a watched standing makes it a claim.
        dated = latest.get(key)
        days[key] = (
            day_in(last_moment_of(*dated), dated[2]) if dated else timezone.localdate(updated_at)
        )
    if not any(kind == "show" for kind, _ in days):
        return days
    specials = progress_includes_specials(user)
    seasons = TvSeason.objects.filter(show_id__in=show_ids)
    # A season still to come is not watched, whatever its series says.
    started = seasons_started(seasons, timezone.localdate())
    for season_id, show_id, number in seasons.values_list("id", "show_id", "season_number"):
        own = standings.get(("season", season_id))
        # A season's own word, watched or set by hand, outranks its series'.
        if own is not None and (own[0] == TvProgress.WATCHED or not own[1]):
            continue
        if ("show", show_id) in days and (number != 0 or specials) and season_id in started:
            days[("season", season_id)] = days[("show", show_id)]
    return days


def _level_key(show_id, season_id) -> tuple[str, int]:
    return ("season", season_id) if season_id else ("show", show_id)


def _seasons_under(user, subject):
    """Return the seasons a subject's progress is measured over, or ``None``.

    An episode has nothing under it; specials are dropped when the member counts them out.
    """
    if isinstance(subject, TvSeason):
        return TvSeason.objects.filter(pk=subject.pk)
    if not isinstance(subject, TvShow):
        return None
    seasons = TvSeason.objects.filter(show=subject)
    if not progress_includes_specials(user):
        seasons = seasons.exclude(season_number=0)
    return seasons


def _ticked(user, episode_ids):
    """Count the episodes among ``episode_ids`` the member has logged one by one."""
    return (
        TvWatch.objects.filter(user=user, episode__in=episode_ids)
        .values("episode")
        .distinct()
        .count()
    )


def _claimed_whole_on(user, subject):
    """Return the day the member's word puts the whole of a show or a season behind them."""
    if not isinstance(subject, (TvShow, TvSeason)):
        return None
    show_id = subject.pk if isinstance(subject, TvShow) else subject.show_id
    return watched_moments(user, [show_id]).get((subject_field(subject), subject.pk))


def claims_whole(user, subject) -> bool:
    """Whether the member's standing says the whole of ``subject`` is watched."""
    return _claimed_whole_on(user, subject) is not None


def _aired_since_claim(user, subject) -> tuple[Aired | None, Aired | None]:
    """What is out under ``subject`` today, and what was on the day the member claimed it whole."""
    seasons = _seasons_under(user, subject)
    if seasons is None:
        return None, None
    now = aired_by(seasons, timezone.localdate())
    claimed_day = _claimed_whole_on(user, subject) if user.is_authenticated else None
    return now, None if claimed_day is None else aired_by(seasons, claimed_day)


def _progress_under(user, now, then):
    """Return how many episodes count as watched: every one out on the claimed day, and ticks.

    A tick counts once its episode is out, an episode seen at a press screening on the day it airs.
    """
    if not user.is_authenticated or now is None:
        return 0
    if then is None:
        return _ticked(user, now.episodes)
    return then.count + _ticked(user, now.episodes - then.episodes)


def _catch_up_rows(user, now, then):
    return list(
        TvEpisode.objects.filter(pk__in=now.episodes - then.episodes)
        .exclude(watches__user=user)
        .select_related("season__show")
        .order_by("season__season_number", "episode_number")
    )


def new_episodes_for(user, subject):
    """Count what has come out under ``subject`` since the member marked it watched, unlogged.

    The rows :func:`episodes_to_catch_up` lists, and those of the seasons it reads in first.
    """
    now, then = _aired_since_claim(user, subject)
    if then is None:
        return 0
    unread = sum(now.uncatalogued[pk] for pk in now.unread if pk not in then.unread)
    return len(_catch_up_rows(user, now, then)) + unread


def episodes_to_catch_up(user, subject):
    """List what came out since the member marked ``subject`` watched and is not logged."""
    now, then = _aired_since_claim(user, subject)
    return [] if then is None else _catch_up_rows(user, now, then)


def seasons_to_read(user, subject) -> list[TvSeason]:
    """The seasons whose episodes :func:`new_episodes_for` counts without a row to list them."""
    now, then = _aired_since_claim(user, subject)
    if then is None:
        return []
    unread = [pk for pk in now.unread if pk not in then.unread]
    return list(TvSeason.objects.filter(pk__in=unread).select_related("show"))


def _progress_and_total(user, subject):
    now, then = _aired_since_claim(user, subject)
    watched = _progress_under(user, now, then)
    return watched, max(watched, now.count)


def season_progress(user, season):
    """Return how many of a season's episodes a member logged, and how many are out.

    The total is TMDB's count, not the catalogued rows (episodes ingest lazily), less unaired.
    """
    return _progress_and_total(user, season)


def show_progress(user, show):
    """Return how many of a show's episodes a member logged, and how many are out.

    Summed season by season as :func:`season_progress` does; specials follow the member's setting.
    """
    return _progress_and_total(user, show)


def ticked_through(user, subject) -> bool:
    """Whether the member ticked every episode out under a show or a season, one by one.

    Nothing known to be out is not ticked through.
    """
    seasons = _seasons_under(user, subject)
    if seasons is None:
        return False
    now = aired_by(seasons, timezone.localdate())
    return bool(now.count) and _progress_under(user, now, None) >= now.count


def progress_includes_specials(user):
    """Whether a member counts a show's specials in its progress (default no)."""
    profile = getattr(user, "userprofile", None) if user.is_authenticated else None
    return bool(getattr(profile, "progress_includes_specials", False))


def watched_episode_counts(user, show):
    """Map each season id to how many of its episodes the member logged, in one query."""
    if not user.is_authenticated:
        return {}
    rows = (
        TvWatch.objects.filter(user=user, episode__season__show=show)
        .values("episode__season")
        .annotate(n=Count("episode", distinct=True))
    )
    return {row["episode__season"]: row["n"] for row in rows}


def progressed_shows(user, states, visible: tuple[str, ...] | None = None, *, among=None):
    """Map each show a member stands somewhere on, among ``among`` if given, to when it last moved.

    The standing may sit on a season: reading only the show's own row would miss most of them.
    """
    rows = _among(
        narrowed(TvProgress.objects.live(), visible)
        .filter(user=user, state__in=states)
        .annotate(owner=Coalesce("show_id", "season__show_id")),
        among,
    ).values("owner")
    rows = rows.annotate(latest=Max("updated_at"))
    return {row["owner"]: row["latest"] for row in rows}


def watchlisted_shows(user, visible: tuple[str, ...] | None = None, *, among=None):
    """Map each show a member means to watch to when they said so; a season counts for its show."""
    rows = _among(
        narrowed(TvWatchlist.objects.live(), visible)
        .filter(user=user)
        .annotate(owner=Coalesce("show_id", "season__show_id")),
        among,
    ).values("owner")
    rows = rows.annotate(latest=Max("added_date"))
    return {row["owner"]: row["latest"] for row in rows}


def _among(rows, among):
    return rows if among is None else rows.filter(owner__in=among)


def _given_up_on(user, visible=None, *, among=None):
    """The shows a member's own decision keeps off both shelves of seen things.

    Giving up is said about the series and outranks a season finished.
    """
    rows = narrowed(TvProgress.objects.live(), visible).filter(
        user=user, show__isnull=False, state=TvProgress.DROPPED
    )
    if among is not None:
        rows = rows.filter(show_id__in=among)
    return set(rows.values_list("show_id", flat=True))


def shows_shelved(user, show_ids) -> tuple[set[int], set[int], set[int]]:
    """Of ``show_ids``, the series a member has watched, is watching and means to watch."""
    given_up = _given_up_on(user, among=show_ids)
    return (
        set(progressed_shows(user, WATCHED_SHELF_STATES, among=show_ids)) - given_up,
        set(progressed_shows(user, WATCHING_SHELF_STATES, among=show_ids)) - given_up,
        set(watchlisted_shows(user, among=show_ids)),
    )


# Standings a member's own page reads a show under: "under way" is its own shelf, not folded into
# "seen".
WATCHED_SHELF_STATES = (TvProgress.WATCHED,)
WATCHING_SHELF_STATES = (TvProgress.WATCHING,)


def remote_reviews(subject, *, viewer):
    """Return the reviews peers published about this subject, most recent first.

    Written reviews from followed accounts only (a bare grade weighs on :func:`remote_rating`).
    """
    return (
        unseen_by(
            without_removed(
                FediRemoteTvReview.objects.filter(
                    audience=PUBLIC_AUDIENCE, **{subject_field(subject): subject}
                ),
                "ap_id",
                as_minted=True,
            ),
            viewer,
            "remote_actor__id",
        )
        .exclude(review="")
        .select_related("remote_actor")
    )


def remote_ratings(actor, show_ids):
    """Map each show to the grade one account elsewhere gave it, folded up its tree.

    :func:`member_ratings` for a peer: a TV note names its show at any level.
    """
    if not show_ids:
        return {}
    rows = _graded_rows(
        without_removed(
            FediRemoteTvReview.objects.filter(remote_actor=actor, audience=PUBLIC_AUDIENCE).filter(
                Q(show_id__in=show_ids)
                | Q(season__show_id__in=show_ids)
                | Q(episode__season__show_id__in=show_ids)
            ),
            "ap_id",
            as_minted=True,
        ),
        grader="remote_actor_id",
        recency=("published", "pk"),
    )
    per_show = {}
    for row in rows:
        per_show.setdefault(row["show_of"], []).append(row)
    grades = {}
    for show_id, show_rows in per_show.items():
        value = _show_values(show_rows, "remote_actor_id").get(actor.pk)
        if value is not None:
            grades[show_id] = value
    return grades


def episode_totals(show_ids):
    """Map each show to how many episodes it holds: TMDB's count per season, specials included."""
    if not show_ids:
        return {}
    rows = (
        TvSeason.objects.filter(show_id__in=show_ids)
        .annotate(ingested=Count("episodes"))
        .values("show_id", "episode_count", "ingested")
    )
    totals = {}
    for row in rows:
        held = max(row["episode_count"], row["ingested"])
        totals[row["show_id"]] = totals.get(row["show_id"], 0) + held
    return totals


def latest_watch_dates(user, show_ids=None, visible: tuple[str, ...] | None = None):
    """Map each show to the most recent day the member says they saw any of it.

    Dated by the viewings, at whichever level logged, not by the shelf.
    """
    if show_ids is not None and not show_ids:
        return {}
    rows = narrowed(TvWatch.objects.filter(user=user), visible).annotate(
        owner=Coalesce("show_id", "season__show_id", "episode__season__show_id")
    )
    if show_ids is not None:
        rows = rows.filter(owner__in=show_ids)
    rows = rows.values("owner").annotate(latest=Max("watched_date"))
    return {row["owner"]: row["latest"] for row in rows}


def latest_watch_days(user, show_ids) -> dict:
    """Map each show to the day of the member's latest dated viewing of any of it, its own day."""
    rows = (
        TvWatch.objects.filter(user=user, watched_date__isnull=False)
        .annotate(owner=Coalesce("show_id", "season__show_id", "episode__season__show_id"))
        .filter(owner__in=show_ids)
        .order_by("owner", "-watched_date")
        .distinct("owner")
        .values_list("owner", "watched_date", "watched_zone")
    )
    return {owner: day_in(moment, zone) for owner, moment, zone in rows}


def _not_given_up(user, shelved, visible=None):
    """Drop the series the member said, of the series itself, that they gave up on."""
    for show_id in _given_up_on(user, visible):
        shelved.pop(show_id, None)
    return shelved


def _dated(user, shelved, visible=None, *, undated_by_viewings=True):
    """Pair each show with the day the member last said they saw any of it.

    An undated viewing stays undated; a series nobody logged is dated by its shelving.
    """
    seen = latest_watch_dates(user, list(shelved), visible)
    shows = TvShow.objects.in_bulk(shelved)
    return [
        (
            shows[show_id],
            seen[show_id] if show_id in seen and (seen[show_id] or undated_by_viewings) else when,
        )
        for show_id, when in shelved.items()
        if show_id in shows
    ]


def watched_shows(user, visible: tuple[str, ...] | None = None):
    """Return the shows a member has finished, and when they last saw any of one.

    Read off the standing, which is counted from the episodes.
    """
    return _dated(
        user,
        _not_given_up(user, progressed_shows(user, WATCHED_SHELF_STATES, visible), visible),
        visible,
    )


def watching_shows(user, visible: tuple[str, ...] | None = None):
    """Return the shows a member is part way through, and when they last saw one.

    A series they gave up on is on neither shelf.
    """
    return _dated(
        user,
        _not_given_up(user, progressed_shows(user, WATCHING_SHELF_STATES, visible), visible),
        visible,
    )


def watchlist_shows(user, visible: tuple[str, ...] | None = None):
    """Return the shows a member means to watch, and when they said so.

    Read off the intention axis, not narrowed by what they watched since.
    """
    return _dated(user, watchlisted_shows(user, visible), visible, undated_by_viewings=False)


def episodes_between(show_ids, start, end, *, include_specials=False):
    """Every episode of these series airing within a window, in airing order.

    An undated episode is left out: it has no day to fall on.
    """
    if not show_ids:
        return []
    episodes = TvEpisode.objects.filter(
        season__show_id__in=show_ids, air_date__gte=start, air_date__lte=end
    )
    if not include_specials:
        episodes = episodes.exclude(season__season_number=0)
    return list(
        episodes.select_related("season", "season__show").order_by(
            # Explicit: Meta.ordering is by the season's primary key, which is not airing order.
            "air_date",
            "season__show__title",
            "season__season_number",
            "episode_number",
        )
    )


def released_episodes_under(subject):
    """Every episode of a container that has come out, in airing order."""
    if isinstance(subject, TvSeason):
        seasons = TvSeason.objects.filter(pk=subject.pk)
    elif isinstance(subject, TvShow):
        seasons = TvSeason.objects.filter(show=subject)
    else:
        return []
    out = aired_by(seasons, timezone.localdate()).episodes
    return list(TvEpisode.objects.filter(season__in=seasons, pk__in=out))
