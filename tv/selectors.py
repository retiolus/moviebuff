"""Read queries over the TV catalogue, identity and tracking."""

from __future__ import annotations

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
from moviebuff.viewing_dates import NEWEST_FIRST, OLDEST_FIRST, last_moment_of, recency
from moviebuff.viewings import grade_holder
from moviebuff.visibility import narrowed, readable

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
    """A subject named only by its place in a source's numbering.

    The last resort, when no external id pins the subject down: which show, in
    which scheme, at which season and episode number.
    """

    show: TvShow
    ordering_scheme: str
    season_number: int
    episode_number: int


def resolve_subject(provider=None, value=None, *, positional=None, believe_peers: bool = True):
    """Return the canonical TV subject an external reference names, or ``None``.

    Certainty first: an external id resolves an exact object, so it is tried
    before a mere position in a numbering a source is free to renumber. The
    canonical TMDB anchors are matched on the rows themselves; every other id is
    read from :class:`~tv.models.TvExternalId`. Only when no id resolves does
    ``positional`` fall back to matching a source's own numbers, and then the
    canonical numbers. ``believe_peers`` off leaves out an id only another
    server paired, first claim standing.

    Pure database work: it never reaches the network. A caller that first has to
    fetch and ingest an unknown subject does that off the request cycle, on
    Celery, and calls this once the rows exist.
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
    # The last resort, and the only path without a uniqueness guard behind it: the
    # constraint holds one row per episode, and nothing in the schema can hold one
    # per slot, since a show is two joins away. :mod:`tv.numbering`, the writer, only
    # fills a slot it has just read empty; ``.first()`` under the model's ordering is
    # a deterministic tie-break should two writers still meet there.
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
    # The canonical scheme carries no numbering row: its numbers are the episode's
    # own, so fall through to them rather than expecting a redundant projection.
    if positional.ordering_scheme == TMDB_AIRED:
        return TvEpisode.objects.filter(
            season__show=positional.show,
            season__season_number=positional.season_number,
            episode_number=positional.episode_number,
        ).first()
    return None


# --- Member tracking reads --------------------------------------------------


def progress_state(user, subject):
    """Return how far the member has got through a show or a season, or ``None``.

    One of the two axes a standing is read along; :func:`in_watchlist` is the
    other. An episode has neither — it is seen or it is not — so it answers
    ``None`` rather than raising, because a page renders all three levels through
    the same card.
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

    Independent of :func:`progress_state`: a series watched to the end can sit on
    the list again to be rewatched, which is the whole reason the two axes were
    pulled apart. An episode is never on a list.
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


def progress_entry(user, subject):
    """Return the live standing row, or ``None`` — what :func:`progress_state` reads."""
    if not user.is_authenticated or isinstance(subject, TvEpisode):
        return None
    field = subject_field(subject)
    return TvProgress.objects.live().filter(user=user, **{field: subject}).first()


def shelf_subjects(user, shelf_state, visible: tuple[str, ...] | None = None):
    """The subjects currently on one of a member's shelves, innermost first.

    What a peer dereferencing the shelf collection is answered with: where the
    member stands **now**, never how they got there. The history is the note
    stream's business, and the two are deliberately different documents.
    """
    if shelf_state == "watchlist":
        rows = TvWatchlist.objects.live().filter(user=user)
    else:
        rows = TvProgress.objects.live().filter(user=user, state=shelf_state)
    rows = narrowed(rows, visible).select_related("show", "season", "season__show")
    return [row.subject for row in rows if row.subject is not None]


def logged_watch(subject, user):
    """Return the viewing the interface treats as this member's log of subject.

    One log per subject in the interface, edited in place, though the model can
    hold several — an import, a rewatch: the one holding the subject's one rating
    and one review, else the first, exactly as for a movie.
    """
    return grade_holder(TvWatch.objects.filter(user=user, **{subject_field(subject): subject}))


def watch_diary(subject, user):
    """Return everything a member logged about subject, most recent first."""
    field = subject_field(subject)
    return TvWatch.objects.filter(user=user, **{field: subject})


def _under(subject, *, on="", episodes=True):
    """The filter reaching a subject and everything below it, on a given column path.

    ``on`` is the prefix a table names its subject through — empty for the tracking
    tables, ``"ticks__"`` for a run, which is filed under the episodes it holds
    rather than under the thing it turned out to be about. ``episodes`` is off for
    the two tables that hold no episode column.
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

    Every row carries what it is about — its level, its name and its address —
    because a hierarchical history draws rows from below the page it is on, and
    a control that assumed the page's own subject would take back the wrong
    thing. ``action_level`` and ``action_id`` are what a Delete aims at.

    A row names itself only where that is not the page it is drawn on. Rows from
    below need naming or three levels are indistinguishable; a row about the page
    itself is already named by the heading above it, and saying it again drew
    "Season 1" three times down a season's own history — which is the film page's
    rule too, kept there by a history that carries no name at all.
    """
    level = subject.__class__.__name__.removeprefix("Tv").lower()
    row = {
        "kind": kind,
        "id": entry.pk,
        "level": level,
        "label": "" if subject == page else _entry_label(subject),
        "url": subject.get_absolute_url(),
        # What a control on this row aims at, which is the row's own subject and
        # never the page's — the two differ on every row drawn from below.
        "action_level": level,
        "action_id": subject.pk,
        "when": when,
        "rating": None,
        "review": "",
        "note_url": getattr(entry, "ap_object_id", ""),
        # When the member took this back, if they did. The shelf stopped counting
        # it the moment they did; the history is the one page that still shows it,
        # because the post it published is still out there being read.
        "removed": getattr(entry, "removed_at", None),
        # Whether taking this back is a question rather than a press: an old
        # gesture whose post is still being read is not the interface's to
        # destroy without asking.
        "asks": asks_before_retracting(entry),
        "children": [],
    }
    row.update(extra)
    return row


def subject_history(subject, user):
    """Return everything ``user`` did about ``subject`` or anything under it.

    The card above says where the subject stands; this says how it got there. It
    reads downwards, so a series answers for its seasons and their episodes, a
    season for its episodes, and an episode only for itself — which is what makes
    the same block worth drawing on all three pages instead of two nearly empty
    lines on the one that matters most.

    What it lists is **gestures**, not writes. Ticking an episode inside a run is
    not a gesture of its own — the run is — and the episodes swept in by a viewing of
    a season are that viewing, not ten more things that happened. Both are folded into
    the row that caused them, where they can be opened but do not drown the page:
    a series marked whole would otherwise draw two hundred lines and bury the two
    that mean anything. A standing the count wrote is not a gesture either, and
    is left out for the same reason.
    """
    if not user.is_authenticated:
        return []
    rows = []
    # The history is the one reader that wants a viewing the member took back:
    # everywhere else forgetting it is the point. See moviebuff.shelf_rows.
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
        # What the run did *on this page*. A run that reached a second season is
        # about the series, and drawing it that way on a season page made the
        # history read upward — the one thing it must not do. Below its own
        # subject it is named by the page it is on.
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
        # A standing a count put there is nobody's gesture, and it publishes
        # nothing — the ticked episodes underneath are the statement, and they
        # have rows of their own. It was drawn all the same, under the same badge
        # and the same date as the run that caused it, offering a Delete that
        # cleared a row the recount wrote straight back.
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
                    # Only a standing the member typed is theirs to take back —
                    # the card one panel up has said so since `progress_is_typed`.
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

    # Newest first, as every feed reads: what was done last is what a member
    # comes back to check. Two things can land on the same moment; the rest of
    # the key settles it, so the order is the same on every page load.
    rows.sort(key=lambda row: (recency(row["when"]), row["kind"], row["id"]), reverse=True)
    return rows


def published_as(viewing) -> str:
    """Whether a viewing's post went out as a rating or a review, read off that post.

    ``"rating"`` or ``"review"`` for a grade or words given to something already
    finished, ``""`` for a viewing — and for one with no post standing.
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

    Two kinds fold, and each is folded by a column rather than by a resemblance. A
    tick inside a run belongs to the run. A tick swept in by a viewing of the season
    or the series above it belongs to that viewing. A tick answering to neither — an
    imported one, say — is somebody's own record of one episode and keeps its row,
    and so does any tick they graded or reviewed, whatever wrote it, and any swept
    tick whose own note is still up: that is a post on every server holding it, and
    folding it would hide the post here.

    Returns the tick ids that are spoken for, the ticks each run holds, and the
    ticks each viewing swept.
    """
    ticks = (
        TvWatch.objects.filter(_under(subject), user=user, episode__isnull=False)
        .select_related("episode", "episode__season", "activity")
        .order_by(*OLDEST_FIRST)
    )
    run_ticks, swept_ticks, folded_into = {}, {}, set()
    for tick in ticks:
        # Grading or reviewing an episode is a gesture about that episode, so it
        # keeps its row whatever swept it in or ran it off. Stated once here
        # rather than in each of the two columns above.
        if tick.rating is not None or tick.review:
            continue
        if tick.session_id:
            run_ticks.setdefault(tick.session_id, []).append(tick)
        elif tick.swept_by_id and tick.swept_by_id in in_scope and not _speaks(tick):
            swept_ticks.setdefault(tick.swept_by_id, []).append(tick)
        else:
            # Folded into a gesture this page cannot draw — a season's viewing, read
            # from the episode's own page — so it stands for itself here. It used
            # to be folded away regardless, which left an episode swept in by a
            # season's viewing with no history at all.
            continue
        folded_into.add(tick.pk)
    return folded_into, run_ticks, swept_ticks


def _within(page, subject):
    """Return whichever of the two is the narrower — what the row is about here.

    A gesture reaching wider than the page is drawn as what it did on the page,
    so that a history never points a reader upward at something they did not open.
    """
    depth = {TvShow: 0, TvSeason: 1, TvEpisode: 2}
    return subject if depth[type(subject)] >= depth[type(page)] else page


def _run_state(user, run):
    """The badge a run wears: what it actually reached, not a flat "watched".

    Every run row wore the same green "Watched" badge, so an evening one episode
    into a ten-episode season read as a season finished.
    """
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
    """The episodes a run covered, in airing order, as season/number pairs.

    What the run's note says it was about beyond the subject: a season under way
    says nothing that a second evening on the same season does not say too, and
    these are what tell the two apart.
    """
    return list(
        session.ticks.order_by(
            "episode__season__season_number", "episode__episode_number"
        ).values_list("episode__season__season_number", "episode__episode_number")
    )


def _beyond(ticks, drawn):
    """The episodes a run's fold has left to say, once the row has said its own.

    A run of one episode is drawn as that episode, and the fold under it then
    repeats the row: "S02E01 ▸ 1 episode ▸ S02E01". Common since a run stops at
    the season it is on — an evening walking into the next season leaves one
    episode behind in a run of its own.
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
        .select_related("user", "user__userprofile")
    )
    if exclude_user is not None:
        reviews = reviews.exclude(user=exclude_user)
    return reviews


def episode_logs(user, season):
    """Map each episode of a season to the member's representative log of it.

    One query for the whole season, so an episode list does not ask per row
    whether it has been seen. The representative is picked the way
    :func:`logged_watch` picks one: a graded or reviewed viewing over a bare one.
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

    Nothing beats an empty slot; a graded or reviewed viewing beats a bare one.
    Rows are seen newest first, so the first to fill a slot is the most recent.
    """
    if current is None:
        return True
    return (
        current.rating is None
        and not current.review
        and (candidate.rating is not None or bool(candidate.review))
    )


# --- Ratings, folded up the tree -------------------------------------------
#
# Every rating figure a page shows is the same measurement of a population: each
# grader's own grade for the subject, averaged over the graders who have one.
# What makes a series unlike a film is that somebody may never have graded the
# series itself and still have said plenty about it, so their grade for it has to
# be worked out from what they said underneath.
#
# Two rules settle every case. What somebody said *at* a level is what they think
# of it, so a direct grade is never averaged away by the grades below it. And a
# level nobody graded is the mean of the levels **directly** under it — of the
# seasons for a series, not of every episode pooled together, so that a
# twenty-four-episode season does not outvote a six-episode one in what somebody
# thinks of the show.
#
# The same three folds serve the four figures the interface shows: what members
# here gave a subject, what accounts elsewhere gave it, and either read for a
# whole shelf at once. They differ only in which table the grades come from and
# in what counts as one grader.


def _graded_rows(queryset, *, grader, recency):
    """One row per grader and per thing graded, the most recent, with its place.

    Deduplicating in Python rather than in SQL is what keeps a whole series to one
    query: the alternative is a window function per level, and the rows are few —
    one per grader per thing they graded. ``recency`` names the columns that decide
    which of a grader's rows is the one that counts, newest first, and a row saying
    nothing about when sorts last rather than winning by default.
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

    The seasons weigh alike, and each is itself their grade for that season or the
    mean of the episodes they graded in it. This is the whole difference between
    "the mean of the seasons" and "the mean of every episode".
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
    # Applied second, so a season somebody graded outright keeps their word over
    # whatever its episodes came to.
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
            # A special is not one of the seasons a series is made of, and the
            # fold weighs seasons alike — so one special graded 5 sat level with a
            # nine-episode season graded 1 and pulled the series to 3.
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

    One value per member, folded up their own tree, then averaged. Somebody who
    graded only episodes counts once, with what those episodes say about the thing
    being read — not once per episode. Only grades anyone may read are counted,
    as on a film's page: see :func:`movies.selectors.member_rating`.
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

    The same measurement of another population, folded by the same two rules, so
    that the two lines a page shows can be read against each other rather than
    being two different statistics wearing the same widget. It covers only what
    reached this server.
    """
    return _average(
        _values_per_grader(
            # Public grades only, and none from a server kept away, as on a
            # film's page.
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

    What the card means by "Your rating". It used to read the viewing on the
    subject itself, so somebody who had graded every episode of a series was told
    they had not rated it — while their own poster card for the same series, and
    the public figure beside it, both said 4.0. One fold, read three times, has to
    give one answer.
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

    :func:`member_rating` for a whole shelf at once and for one member rather than
    all of them — the same two rules, in one query instead of one per row.
    ``visible`` keeps the grades of those visibilities, every one when ``None``.
    """
    if not show_ids:
        return {}
    rows = _graded_rows(
        narrowed(TvWatch.objects.filter(user=user), visible).filter(
            Q(show_id__in=show_ids)
            | Q(season__show_id__in=show_ids)
            | Q(episode__season__show_id__in=show_ids)
        ),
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


# --- Derived progression ----------------------------------------------------


def marked_watched_on(user, subject):
    """Return the day the member declared ``subject`` watched, or ``None``.

    The viewing is the statement — it is what federates and what carries the day
    — and the shelf stands in for one set without a viewing behind it, which is
    what a shelf moved by hand leaves, or behind an undated one. A viewing dated
    to a month or a year speaks for the end of it.
    """
    if not user.is_authenticated:
        return None
    field = subject_field(subject)
    latest = (
        TvWatch.objects.filter(user=user, **{field: subject}, watched_date__isnull=False)
        .order_by(*NEWEST_FIRST)
        .values_list("watched_date", "watched_precision")
        .first()
    )
    if latest is not None:
        return last_moment_of(*latest)
    if isinstance(subject, TvEpisode):
        return None
    return (
        TvProgress.objects.live()
        .filter(user=user, state=TvProgress.WATCHED, **{field: subject})
        .values_list("updated_at", flat=True)
        .first()
    )


def _seasons_under(user, subject):
    """Return the seasons a subject's progress is measured over, or ``None``.

    An episode has nothing under it. A member who counts a show's specials out of
    its progress is not behind because one aired, so they are dropped here too.
    """
    if isinstance(subject, TvSeason):
        return TvSeason.objects.filter(pk=subject.pk)
    if not isinstance(subject, TvShow):
        return None
    seasons = TvSeason.objects.filter(show=subject)
    if not progress_includes_specials(user):
        seasons = seasons.exclude(season_number=0)
    return seasons


def _out_by(seasons, cutoff):
    """Count the episodes of ``seasons`` that had come out by ``cutoff``.

    Read from the episode rows where there are any, and from the season's own
    declared count where there are none — episodes ingest lazily, so a season
    nobody has opened would otherwise read as empty rather than as unopened. A
    row with no date is one the catalogue already lists, so it counts as out; a
    whole season with no date is not, because a date nobody knows cannot be shown
    to have passed.
    """
    rows = TvEpisode.objects.filter(season__in=seasons)
    ingested = dict(rows.values("season").annotate(n=Count("pk")).values_list("season", "n"))
    out = dict(
        rows.filter(Q(air_date__isnull=True) | Q(air_date__lte=cutoff))
        .values("season")
        .annotate(n=Count("pk"))
        .values_list("season", "n")
    )
    counted = 0
    for season_id, air_date, declared in seasons.values_list("id", "air_date", "episode_count"):
        if ingested.get(season_id):
            counted += out.get(season_id, 0)
        elif air_date is not None and air_date <= cutoff:
            counted += declared
    return counted


def _ticked(user, seasons, **only):
    """Count the episodes of these seasons the member has logged one by one."""
    return (
        TvWatch.objects.filter(user=user, episode__season__in=seasons, **only)
        .values("episode")
        .distinct()
        .count()
    )


def _claimed_whole_on(user, subject):
    """Return the day the member's word puts the whole of ``subject`` behind them.

    Not simply the day a viewing was filed on it. Marking it watched always writes
    one — it is what federates — even through the picker, and somebody who
    ticks the first thirteen seasons of a twenty-two season series in one save
    answered the boxes in front of them; they did not declare the series finished.
    Read as a claim on the whole, that viewing filled the bar to four hundred of
    four hundred, above a card still reading "under way" and a season list showing
    nine seasons with nothing seen in them.

    The standing is the word. It says watched when the member typed it — a series
    logged from a list that named no episodes, which is the case this rule exists
    for — or when the count of what is ticked agrees, and only then may a viewing
    speak for the episodes nobody ticked one by one.
    """
    entry = progress_entry(user, subject)
    if isinstance(subject, TvSeason) and _inherits_show_standing(user, subject, entry):
        subject = subject.show
        entry = progress_entry(user, subject)
    if entry is None or entry.state != TvProgress.WATCHED:
        return None
    return marked_watched_on(user, subject)


def _inherits_show_standing(user, season, entry):
    """Whether a season is spoken for by its show's standing rather than its own.

    A series marked watched is watched season by season too, or its season pages
    would read as barely started. Unless the member said otherwise of the season
    itself: a standing counted from its ticks is not saying otherwise, it is the
    episode caught up since. The specials only when the member counts them, as
    the show's own progress does.
    """
    if entry is not None and (entry.state == TvProgress.WATCHED or not entry.derived):
        return False
    return season.season_number != 0 or progress_includes_specials(user)


def claims_whole(user, subject) -> bool:
    """Whether the member's standing says the whole of ``subject`` is watched."""
    return _claimed_whole_on(user, subject) is not None


def _progress_under(user, subject):
    """Return how many episodes of ``subject`` count as watched.

    Ticks are the ground truth, but a viewing is a statement about the whole thing:
    a series logged from a list that said nothing about its episodes ticks none
    of them, and reading that as "none seen" contradicts the word on the shelf
    right above it. A viewing therefore claims everything that had come out on the
    day it was made — never anything that had not, so a run still airing is not
    counted as seen to its end, and never at all unless the standing says the
    whole thing is watched (see :func:`_claimed_whole_on`). What aired after
    that day counts as it is ticked off.
    """
    seasons = _seasons_under(user, subject)
    if not user.is_authenticated or seasons is None:
        return 0
    claimed_on = _claimed_whole_on(user, subject)
    if claimed_on is None:
        return _ticked(user, seasons)
    claimed_day = timezone.localtime(claimed_on).date()
    return _out_by(seasons, claimed_day) + _ticked(user, seasons, episode__air_date__gt=claimed_day)


def new_episodes_for(user, subject):
    """Count what has come out under ``subject`` since the member marked it watched.

    The difference between what is out now and what the viewing speaks for. An
    episode still to come is not in it — nobody is behind on a thing that has
    not happened — and a subject nobody marked has nothing to be late for. Nor
    has one somebody is still working through: they are not behind on the rest
    of it, they simply have not finished, which the bar already says.
    """
    seasons = _seasons_under(user, subject)
    if seasons is None:
        return 0
    claimed_on = _claimed_whole_on(user, subject)
    if claimed_on is None:
        return 0
    return max(0, _out_total(seasons) - _progress_under(user, subject))


def episodes_to_catch_up(user, subject):
    """List what came out since the member marked ``subject`` watched and is not logged.

    The rows behind :func:`new_episodes_for`'s count, which the catch-up dialog
    offers one by one: somebody may have seen the first of three, not all three.
    """
    seasons = _seasons_under(user, subject)
    claimed_on = _claimed_whole_on(user, subject) if seasons is not None else None
    if claimed_on is None:
        return []
    return list(
        TvEpisode.objects.filter(
            season__in=seasons,
            air_date__gt=timezone.localtime(claimed_on).date(),
            air_date__lte=timezone.localdate(),
        )
        .exclude(watches__user=user)
        .select_related("season__show")
        .order_by("season__season_number", "episode_number")
    )


def _out_total(seasons):
    """Count the episodes of ``seasons`` that are out today.

    What TMDB says a season holds, or the rows catalogued when that is more, less
    the rows dated ahead: an episode still to come is not one anybody is missing.
    A season nobody has opened is left out whole while its own date is ahead.
    """
    today = timezone.localdate()
    rows = seasons.annotate(
        ingested=Count("episodes"),
        ahead=Count("episodes", filter=Q(episodes__air_date__gt=today)),
    ).values("air_date", "episode_count", "ingested", "ahead")
    counted = 0
    for row in rows:
        if not row["ingested"] and row["air_date"] is not None and row["air_date"] > today:
            continue
        counted += max(row["episode_count"], row["ingested"]) - row["ahead"]
    return counted


def _progress_and_total(user, seasons, subject):
    watched = _progress_under(user, subject)
    return watched, max(watched, _out_total(seasons))


def season_progress(user, season):
    """Return how many of a season's episodes a member logged, and how many are out.

    The total is what TMDB says the season holds, not how many rows happen to be
    catalogued — episodes ingest lazily, so counting rows would call a
    half-browsed season complete — less what has not aired yet.
    """
    return _progress_and_total(user, TvSeason.objects.filter(pk=season.pk), season)


def show_progress(user, show):
    """Return how many of a show's episodes a member logged, and how many are out.

    Summed season by season as :func:`season_progress` counts them, so it stands
    for the whole show even when only some seasons have been opened. The specials
    (season 0) are counted or not by the member's own setting, so a show watched
    but for its specials can read complete.
    """
    return _progress_and_total(user, _seasons_under(user, show), show)


def progress_includes_specials(user):
    """Whether a member counts a show's specials in its progress (default no).

    Read by the roll-up as well as by the bars, so that what a series has to hold
    to count as finished is the same question the progress bar answers.
    """
    profile = getattr(user, "userprofile", None) if user.is_authenticated else None
    return bool(getattr(profile, "progress_includes_specials", False))


def watched_episode_counts(user, show):
    """Map each season id to how many of its episodes the member logged.

    One query for a show's whole season list, so the show page does not count
    progress a season at a time.
    """
    if not user.is_authenticated:
        return {}
    rows = (
        TvWatch.objects.filter(user=user, episode__season__show=show)
        .values("episode__season")
        .annotate(n=Count("episode", distinct=True))
    )
    return {row["episode__season"]: row["n"] for row in rows}


def progressed_shows(user, states, visible: tuple[str, ...] | None = None):
    """Map each show a member stands somewhere on to when that standing last moved.

    A member's standing is recorded wherever they happen to be — the show as a
    whole, or a season of it — and both say the same thing about the series.
    Reading only the show's own row missed a series whose standing was set on its
    seasons, which is how most of them get one.
    """
    rows = (
        narrowed(TvProgress.objects.live(), visible)
        .filter(user=user, state__in=states)
        .annotate(owner=Coalesce("show_id", "season__show_id"))
        .values("owner")
        .annotate(latest=Max("updated_at"))
    )
    return {row["owner"]: row["latest"] for row in rows}


def watchlisted_shows(user, visible: tuple[str, ...] | None = None):
    """Map each show a member means to watch to when they said so.

    A season set aside stands for its series here: the profile lists series, and
    someone who put season 2 on their list means to watch that series.
    """
    rows = (
        narrowed(TvWatchlist.objects.live(), visible)
        .filter(user=user)
        .annotate(owner=Coalesce("show_id", "season__show_id"))
        .values("owner")
        .annotate(latest=Max("added_date"))
    )
    return {row["owner"]: row["latest"] for row in rows}


def _given_up_on(user, visible=None):
    """The shows a member's own decision keeps off both shelves of seen things.

    Giving up is the one thing no count can notice, and it is said about the
    series as a whole — so it outranks a season of it they did finish. A series
    they gave up on is on neither shelf: neither is a list anybody browses for
    something to watch tonight.
    """
    return set(
        narrowed(TvProgress.objects.live(), visible)
        .filter(user=user, show__isnull=False, state=TvProgress.DROPPED)
        .values_list("show_id", flat=True)
    )


# The standings a member's own page reads a show under. Once a run is only
# *watched* when every announced episode has been seen, folding "under way" in
# with "seen" would put almost every series still coming out on the watched
# shelf and leave the word meaning nothing — so they are two shelves. What the
# list holds is the other axis, read by :func:`watchlisted_shows`.
WATCHED_SHELF_STATES = (TvProgress.WATCHED,)
WATCHING_SHELF_STATES = (TvProgress.WATCHING,)


def remote_reviews(subject, *, viewer):
    """Return the reviews peers published about this subject, most recent first.

    The TV read of ``federated_reviews``, down to the same rule: only what
    reached this server, from accounts someone here follows, filed against the
    canonical subject — and only what was written. An entry carrying nothing but a
    grade weighs on :func:`remote_rating`, which is where a page says grades.
    None by an account kept from ``viewer``, nor read off a post a moderator removed.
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

    :func:`member_ratings` for a peer, and it exists for the same reason: the card
    on their shelf and the figure on the series page have to be the same
    measurement. The shelf read whichever grade had arrived last, and every TV
    note names its show whatever level it is about — so a peer who graded a series
    2 and then one episode 5 had a card reading 5 beside a page reading 2.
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
    """Map each show to how many episodes it holds, TMDB's count per season.

    What TMDB says a season holds, or the rows catalogued when that is more,
    episodes still to air included.
    The specials count — how long a series runs is a fact about the series, not
    about what a particular member means to track.
    """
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

    Every show they have logged anything of when ``show_ids`` is left out.

    A show sits on a shelf as a whole, and the shelf remembers when it was put
    there — which is not when it was watched. Marking a show watched years after
    the fact would otherwise date it today, and watching a new episode of a show
    marked long ago would move nothing at all. Both are the same question, asked
    of the viewings rather than of the shelf: whichever level a viewing was
    logged at, it dates the show it belongs to.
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


def _not_given_up(user, shelved, visible=None):
    """Drop the series the member said, of the series itself, that they gave up on."""
    for show_id in _given_up_on(user, visible):
        shelved.pop(show_id, None)
    return shelved


def _dated(user, shelved, visible=None, *, undated_by_viewings=True):
    """Pair each show with the day the member last said they saw any of it.

    A viewing decides whenever there is one: somebody logging a viewing from
    another decade today is saying when they watched it, not that they watched
    it today — and one who does not remember when is not saying today either,
    so a series whose viewings are all undated is undated. Only a series nobody
    logged is dated by the day it was shelved — and, with ``undated_by_viewings``
    off, one whose viewings say nothing about when: on the watchlist the day it
    was put there is still a day worth ordering by.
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

    Read straight off the standing, which is counted from the episodes for them —
    so a series finished one episode at a time is here without anybody having to
    say so, and one still coming out is not, however up to date they are.
    """
    return _dated(
        user,
        _not_given_up(user, progressed_shows(user, WATCHED_SHELF_STATES, visible), visible),
        visible,
    )


def watching_shows(user, visible: tuple[str, ...] | None = None):
    """Return the shows a member is part way through, and when they last saw one.

    The shelf the split of "seen" into "seen" and "under way" exists for. A series
    they gave up on is on neither: giving up is a decision, and it is not a shelf
    anybody browses for something to watch tonight.
    """
    return _dated(
        user,
        _not_given_up(user, progressed_shows(user, WATCHING_SHELF_STATES, visible), visible),
        visible,
    )


def watchlist_shows(user, visible: tuple[str, ...] | None = None):
    """Return the shows a member means to watch, and when they said so.

    Read straight off the intention axis, and no longer narrowed by what they
    have since watched: the two are independent, so a series finished last year
    and put back on the list to rewatch belongs on both. Taking it off the list
    is the member's own gesture, which the interface offers rather than performs.
    """
    return _dated(user, watchlisted_shows(user, visible), visible, undated_by_viewings=False)


def episodes_between(show_ids, start, end, *, include_specials=False):
    """Every episode of these series airing within a window, in airing order.

    One query for a whole shelf, with the season and the series joined in:
    ``TvEpisode.show`` is a property and not a column, so a row read without
    them is a query per episode on the way to printing its title.

    An episode with no air date is left out, which is deliberately the opposite
    of what the rest of this app does with one. Everywhere else an undated
    episode counts as out, because somebody could have seen it; here there is
    simply no day for it to sit on.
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
            # Spelled out, because Meta.ordering is by the season's primary key
            # — catalogue insertion order, which looks plausible and is not the
            # order anything aired in.
            "air_date",
            "season__show__title",
            "season__season_number",
            "episode_number",
        )
    )


def released_episodes_under(subject):
    """Every episode of a container that has come out, in airing order.

    What a viewing logged at the season or the series level ticks off underneath it. An
    episode with no air date counts as out — the catalogue lists it, so somebody
    could have seen it — while one dated ahead of today never does.
    """
    today = timezone.localdate()
    if isinstance(subject, TvSeason):
        episodes = TvEpisode.objects.filter(season=subject)
    elif isinstance(subject, TvShow):
        episodes = TvEpisode.objects.filter(season__show=subject)
    else:
        return []
    return list(episodes.exclude(air_date__gt=today))
