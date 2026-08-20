"""Read queries over the TV catalogue, identity and tracking."""

from __future__ import annotations

from dataclasses import dataclass
from statistics import fmean

from django.db.models import Count, F, Max, Q
from django.db.models.functions import Coalesce
from django.utils import timezone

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


def resolve_subject(provider=None, value=None, *, positional=None):
    """Return the canonical TV subject an external reference names, or ``None``.

    Certainty first: an external id resolves an exact object, so it is tried
    before a mere position in a numbering a source is free to renumber. The
    canonical TMDB anchors are matched on the rows themselves; every other id is
    read from :class:`~tv.models.TvExternalId`. Only when no id resolves does
    ``positional`` fall back to matching a source's own numbers, and then the
    canonical numbers.

    Pure database work: it never reaches the network. A caller that first has to
    fetch and ingest an unknown subject does that off the request cycle, on
    Celery, and calls this once the rows exist.
    """
    subject = _from_external_id(provider, value)
    if subject is not None:
        return subject
    if positional is not None:
        return _from_positional(positional)
    return None


def _from_external_id(provider, value):
    if not provider or value in (None, ""):
        return None
    value = str(value)
    if provider == PROVIDER_TMDB:
        return _by_int(TvShow.objects, "tmdb_id", value)
    if provider == PROVIDER_TMDB_EPISODE:
        return _by_int(TvEpisode.objects, "tmdb_episode_id", value)
    external = (
        TvExternalId.objects.filter(provider=provider, value=value)
        .select_related("show", "season", "episode")
        .first()
    )
    return external.subject if external is not None else None


def _by_int(manager, field, value):
    try:
        number = int(value)
    except (TypeError, ValueError):
        return None
    return manager.filter(**{field: number}).first()


def _from_positional(positional):
    # The last resort, and the only path without a uniqueness guard behind it: a
    # source is trusted to number each episode at most once per scheme, so a slot
    # names one canonical episode. ``.first()`` under the model's ordering is a
    # deterministic tie-break should a future writer ever break that assumption;
    # the enforcing constraint belongs with that writer, not this read.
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
        TvProgress.objects.filter(user=user, **{field: subject})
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
    return TvWatchlist.objects.filter(user=user, **{field: subject}).exists()


def logged_watch(subject, user):
    """Return the viewing the interface treats as this member's log of subject.

    One log per subject in the interface, edited in place, though the model can
    hold several — a future import, a rewatch. An entry carrying a grade or a
    review wins over a bare one, exactly as it does for a movie.
    """
    field = subject_field(subject)
    entries = TvWatch.objects.filter(user=user, **{field: subject})
    return entries.exclude(rating__isnull=True, review="").first() or entries.first()


def watch_diary(subject, user):
    """Return everything a member logged about subject, most recent first."""
    field = subject_field(subject)
    return TvWatch.objects.filter(user=user, **{field: subject})


def subject_history(subject, user):
    """Return everything ``user`` did about ``subject``, oldest first.

    The TV read of :func:`movies.selectors.movie_history`, and the same rule:
    the card above says where the subject stands, this says how it got there —
    one row per thing that happened, each one something the member can open or
    take back on its own.

    Three tables answer it and no queryset spans them, so the rows are flattened
    to what the page needs. A viewing is one row; each of the two standings is
    another, and each carries the word it is set to now rather than every word it
    has ever been — one row per member and subject is all either axis keeps.
    """
    if not user.is_authenticated:
        return []
    field = subject_field(subject)
    rows = [
        {
            "row": "watch",
            "state": TvProgress.WATCHED,
            "id": entry.id,
            "when": entry.watched_date,
            "rating": entry.rating,
            "review": entry.review,
            "note_url": entry.ap_object_id,
        }
        for entry in TvWatch.objects.filter(user=user, **{field: subject})
    ]
    if not isinstance(subject, TvEpisode):
        rows += [
            {
                "row": "progress",
                "state": entry.state,
                "id": entry.id,
                "when": entry.updated_at,
                "rating": None,
                "review": "",
                "note_url": entry.ap_object_id,
            }
            for entry in TvProgress.objects.filter(user=user, **{field: subject})
        ]
        rows += [
            {
                "row": "watchlist",
                "state": "watchlist",
                "id": entry.id,
                "when": entry.added_date,
                "rating": None,
                "review": "",
                "note_url": entry.ap_object_id,
            }
            for entry in TvWatchlist.objects.filter(user=user, **{field: subject})
        ]
    # Two things can land on the same day; the rest of the key settles it, so the
    # order is the same on every page load rather than whatever the merge did.
    rows.sort(key=lambda row: (row["when"], row["row"], row["id"]))
    return rows


def subject_reviews(subject, *, exclude_user=None):
    """Return members' logged reviews of subject, most recent first."""
    field = subject_field(subject)
    reviews = (
        TvWatch.objects.filter(**{field: subject})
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
    for watch in TvWatch.objects.filter(user=user, episode__season=season).order_by(
        "-watched_date", "-pk"
    ):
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


# --- Ratings, member and rolled up ------------------------------------------


def member_rating(subject):
    """Return the average grade members gave subject and how many gave one.

    One grade per member: someone who logged it more than once counts with the
    grade they gave most recently. Leaf reading — the grade on the subject
    itself, not on anything under it.
    """
    field = subject_field(subject)
    grades = _latest_grades(TvWatch.objects.filter(**{field: subject}), ("user_id",))
    if not grades:
        return None, 0
    return fmean(grades), len(grades)


def season_rating(season, *, direct=None):
    """Return a season's grade, folding its episodes' grades into its own.

    A display figure: the average of what members gave the season as a whole and
    what they gave its episodes, whichever of the two exist. Nothing about it is
    stored or tracked. Returns ``(value, episodes_counted)``. A caller that has
    already read the direct ``(average, count)`` passes it in rather than paying
    for :func:`member_rating` twice.
    """
    direct_average = (direct if direct is not None else member_rating(season))[0]
    episodes = _average_latest_grades(
        TvWatch.objects.filter(episode__season=season), ("user_id", "episode_id")
    )
    return _blend(direct_average, episodes), episodes is not None


def show_rating(show, *, direct=None):
    """Return a show's grade, folding its seasons' and episodes' grades in.

    Returns ``(value, children_counted)``. Bounded to three aggregates however
    many seasons the show has, rather than recursing season by season. Takes the
    direct ``(average, count)`` when the caller already has it.
    """
    direct_average = (direct if direct is not None else member_rating(show))[0]
    seasons = _average_latest_grades(
        TvWatch.objects.filter(season__show=show), ("user_id", "season_id")
    )
    episodes = _average_latest_grades(
        TvWatch.objects.filter(episode__season__show=show), ("user_id", "episode_id")
    )
    value = _blend(direct_average, seasons, episodes)
    return value, (seasons is not None or episodes is not None)


def remote_rating(subject):
    """Return the average grade peers gave this subject and how many gave one.

    The TV read of :func:`movies.selectors.federated_rating`, folded the way a
    member's figure is folded: what accounts elsewhere gave the subject itself
    and what they gave the levels under it, so the two lines a page shows are
    the same measurement taken of two populations. One grade per account, the
    most recently published — an account that marked something twice counts
    once. It covers only what reached this server.
    """
    groups = [_remote_grades(_remote_marks(subject), ("remote_actor_id",))]
    if isinstance(subject, TvShow):
        groups.append(
            _remote_grades(
                FediRemoteTvReview.objects.filter(season__show=subject),
                ("remote_actor_id", "season_id"),
            )
        )
        groups.append(
            _remote_grades(
                FediRemoteTvReview.objects.filter(episode__season__show=subject),
                ("remote_actor_id", "episode_id"),
            )
        )
    elif isinstance(subject, TvSeason):
        groups.append(
            _remote_grades(
                FediRemoteTvReview.objects.filter(episode__season=subject),
                ("remote_actor_id", "episode_id"),
            )
        )
    averages = [fmean([grade for _actor, grade in group]) for group in groups if group]
    accounts = {actor for group in groups for actor, _grade in group}
    return (fmean(averages) if averages else None), len(accounts)


def _remote_marks(subject):
    """Return the marks peers filed against this subject and nothing under it."""
    return FediRemoteTvReview.objects.filter(**{subject_field(subject): subject})


def _remote_grades(queryset, keys):
    """Return ``(account, grade)`` once per group, the most recently published.

    Ordered by what the mark says rather than by when it reached us, and a mark
    that says nothing sorts last instead of winning by default — which is what a
    NULL does in a plain descending order.
    """
    rows = (
        queryset.filter(rating__isnull=False)
        .values(*keys, "remote_actor_id", "rating", "published", "pk")
        .order_by(F("published").desc(nulls_last=True), "-pk")
    )
    seen = set()
    picked = []
    for row in rows:
        group = tuple(row[key] for key in keys)
        if group in seen:
            continue
        seen.add(group)
        picked.append((row["remote_actor_id"], row["rating"]))
    return picked


def _latest_grades(queryset, keys):
    """Return one grade per group named by ``keys``, its most recent."""
    rows = (
        queryset.filter(rating__isnull=False)
        .values(*keys, "rating", "watched_date", "pk")
        .order_by("-watched_date", "-pk")
    )
    seen = set()
    grades = []
    for row in rows:
        group = tuple(row[key] for key in keys)
        if group in seen:
            continue
        seen.add(group)
        grades.append(row["rating"])
    return grades


def _average_latest_grades(queryset, keys):
    grades = _latest_grades(queryset, keys)
    return fmean(grades) if grades else None


def _blend(*values):
    present = [value for value in values if value is not None]
    return fmean(present) if present else None


# --- Derived progression ----------------------------------------------------


def marked_watched_on(user, subject):
    """Return the day the member declared ``subject`` watched, or ``None``.

    The viewing is the statement — it is what federates and what carries the day
    — and the shelf stands in for one set without a viewing behind it, which is
    what a shelf moved by hand leaves.
    """
    if not user.is_authenticated:
        return None
    field = subject_field(subject)
    day = (
        TvWatch.objects.filter(user=user, **{field: subject})
        .order_by("-watched_date")
        .values_list("watched_date", flat=True)
        .first()
    )
    if day is not None:
        return day
    if isinstance(subject, TvEpisode):
        return None
    return (
        TvProgress.objects.filter(user=user, state=TvProgress.WATCHED, **{field: subject})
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


def _out_by(seasons, cutoff, *, count_undated):
    """Count the episodes of ``seasons`` that had come out by ``cutoff``.

    Read from the episode rows where there are any, and from the season's own
    declared count where there are none — episodes ingest lazily, so a season
    nobody has opened would otherwise read as empty rather than as unopened. A
    row with no date is one the catalogue already lists, so it counts as out; a
    whole season with no date is only counted when ``count_undated`` says the
    cutoff is now, because a date nobody knows cannot be shown to have passed.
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
        elif air_date is None and count_undated:
            counted += declared
    return counted


def _ticked(user, seasons):
    """Count the episodes of these seasons the member has logged one by one."""
    return (
        TvWatch.objects.filter(user=user, episode__season__in=seasons)
        .values("episode")
        .distinct()
        .count()
    )


def _progress_under(user, subject):
    """Return how many episodes of ``subject`` count as watched.

    Ticks are the ground truth, but a mark is a statement about the whole thing:
    a series logged from a list that said nothing about its episodes ticks none
    of them, and reading that as "none seen" contradicts the word on the shelf
    right above it. A mark therefore claims everything that had come out on the
    day it was made — never anything that had not, so a run still airing is not
    counted as seen to its end.
    """
    seasons = _seasons_under(user, subject)
    if not user.is_authenticated or seasons is None:
        return 0
    ticked = _ticked(user, seasons)
    mark = marked_watched_on(user, subject)
    if mark is None:
        return ticked
    return max(ticked, _out_by(seasons, timezone.localtime(mark).date(), count_undated=False))


def new_episodes_for(user, subject):
    """Count what has come out under ``subject`` since the member marked it watched.

    The difference between what is out now and what the mark speaks for. An
    episode still to come is not in it — nobody is behind on a thing that has
    not happened — and a subject nobody marked has nothing to be late for.
    """
    seasons = _seasons_under(user, subject)
    if seasons is None:
        return 0
    mark = marked_watched_on(user, subject)
    if mark is None:
        return 0
    out_now = _out_by(seasons, timezone.localdate(), count_undated=True)
    return max(0, out_now - _progress_under(user, subject))


def season_progress(user, season):
    """Return how many of a season's episodes a member logged, and how many exist.

    The total is what TMDB says the season holds, not how many rows happen to be
    catalogued — episodes ingest lazily, so counting rows would call a
    half-browsed season complete. It falls back to the row count only when TMDB
    gave no count.
    """
    return _progress_under(user, season), season.episode_count or season.episodes.count()


def show_progress(user, show):
    """Return how many of a show's episodes a member logged, and how many exist.

    The total sums each season's declared episode count (see
    :func:`season_progress` for why rows would lie), so it stands for the whole
    show even when only some seasons have been opened. The specials (season 0) are
    counted or not by the member's own setting, so a show watched but for its
    specials can read complete.
    """
    include_specials = progress_includes_specials(user)
    total = show_episode_total(show, include_specials=include_specials)
    return _progress_under(user, show), total


def show_episode_total(show, *, include_specials=True):
    """Sum a show's episodes as TMDB counts them, falling back to rows per season.

    The specials are dropped when ``include_specials`` is off, so the total a
    member's progress is measured against matches what they mean to track.
    """
    rows = TvSeason.objects.filter(show=show)
    if not include_specials:
        rows = rows.exclude(season_number=0)
    rows = rows.annotate(ingested=Count("episodes")).values("episode_count", "ingested")
    return sum(max(row["episode_count"], row["ingested"]) for row in rows)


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


def progressed_shows(user, states):
    """Map each show a member stands somewhere on to when that standing last moved.

    A member's standing is recorded wherever they happen to be — the show as a
    whole, or a season of it — and both say the same thing about the series.
    Reading only the show's own row missed a series whose seasons were the thing
    marked, which is how most of them get marked.
    """
    rows = (
        TvProgress.objects.filter(user=user, state__in=states)
        .annotate(owner=Coalesce("show_id", "season__show_id"))
        .values("owner")
        .annotate(latest=Max("updated_at"))
    )
    return {row["owner"]: row["latest"] for row in rows}


def watchlisted_shows(user):
    """Map each show a member means to watch to when they said so.

    A season set aside stands for its series here: the profile lists series, and
    someone who put season 2 on their list means to watch that series.
    """
    rows = (
        TvWatchlist.objects.filter(user=user)
        .annotate(owner=Coalesce("show_id", "season__show_id"))
        .values("owner")
        .annotate(latest=Max("added_date"))
    )
    return {row["owner"]: row["latest"] for row in rows}


def _held_off_watched(user):
    """The shows a member's own decision keeps off the watched shelf.

    Only giving up on the series as a whole does, and only said about the series:
    that is a decision no count can notice, so nothing under it may overrule it.
    Meaning to watch something no longer belongs here — an intention and a fact
    are two axes now, and a series can truthfully be on the list and under way at
    once.
    """
    return set(
        TvProgress.objects.filter(
            user=user,
            show__isnull=False,
            state=TvProgress.DROPPED,
        ).values_list("show_id", flat=True)
    )


# The standings a member's own page reads a show under, next to their films: a
# show watched or under way sits with the films they have seen. What the list
# holds is read from the other axis, by :func:`watchlisted_shows`.
WATCHED_SHELF_STATES = (TvProgress.WATCHED, TvProgress.WATCHING)


def remote_reviews(subject):
    """Return the reviews peers published about this subject, most recent first.

    The TV read of ``federated_reviews``, down to the same rule: only what
    reached this server, from accounts someone here follows, filed against the
    canonical subject — and only what was written. A mark carrying nothing but a
    grade weighs on :func:`remote_rating`, which is where a page says grades.
    """
    return (
        FediRemoteTvReview.objects.filter(**{subject_field(subject): subject})
        .exclude(review="")
        .select_related("remote_actor")
    )


def member_ratings(user, show_ids):
    """Map each show to the grade a member gave it, its parts folded in.

    :func:`show_rating` for a whole shelf at once: the same blend of what was
    given the show, its seasons and its episodes, read in one query instead of
    three per row. One grade per thing graded — the most recent — which is the
    rule :func:`member_rating` reads a single subject by.
    """
    if not show_ids:
        return {}
    rows = (
        TvWatch.objects.filter(user=user, rating__isnull=False)
        .annotate(owner=Coalesce("show_id", "season__show_id", "episode__season__show_id"))
        .filter(owner__in=show_ids)
        .values("owner", "season_id", "episode_id", "rating", "watched_date", "pk")
        .order_by("-watched_date", "-pk")
    )

    latest = {}
    for row in rows:
        level = "episode" if row["episode_id"] else "season" if row["season_id"] else "show"
        graded = row["episode_id"] or row["season_id"] or row["owner"]
        latest.setdefault((row["owner"], level, graded), row["rating"])

    per_level = {}
    for (owner, level, _graded), rating in latest.items():
        per_level.setdefault((owner, level), []).append(rating)

    per_show = {}
    for (owner, _level), grades in per_level.items():
        per_show.setdefault(owner, []).append(fmean(grades))
    return {owner: fmean(averages) for owner, averages in per_show.items()}


def episode_totals(show_ids):
    """Map each show to how many episodes it holds, TMDB's count per season.

    :func:`show_episode_total` for a whole shelf at once, and by the same rule:
    what TMDB says a season holds, or the rows catalogued when that is more.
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


def latest_watch_dates(user, show_ids=None):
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
    rows = TvWatch.objects.filter(user=user).annotate(
        owner=Coalesce("show_id", "season__show_id", "episode__season__show_id")
    )
    if show_ids is not None:
        rows = rows.filter(owner__in=show_ids)
    rows = rows.values("owner").annotate(latest=Max("watched_date"))
    return {row["owner"]: row["latest"] for row in rows}


def _dated(user, marked):
    """Pair each show with the day the member last said they saw any of it.

    A viewing decides whenever there is one: somebody logging a viewing from
    another decade today is saying when they watched it, not that they watched
    it today. Only a series nobody logged is dated by the day it was shelved.
    """
    seen = latest_watch_dates(user, list(marked))
    shows = TvShow.objects.in_bulk(marked)
    return [
        (shows[show_id], seen.get(show_id) or when)
        for show_id, when in marked.items()
        if show_id in shows
    ]


def watched_shows(user):
    """Return the shows a member counts as watched or under way, and when.

    Marked at any level, and a viewing counts as a mark: ticking an episode says
    the series is under way as plainly as moving its shelf does. What the member
    said about the series as a whole still outranks it — a series they mean to
    watch, or gave up on, stays where they put it.
    """
    marked = progressed_shows(user, WATCHED_SHELF_STATES)
    for show_id, seen in latest_watch_dates(user).items():
        marked.setdefault(show_id, seen)
    for show_id in _held_off_watched(user):
        marked.pop(show_id, None)
    return _dated(user, marked)


def watchlist_shows(user):
    """Return the shows a member means to watch, and when they said so.

    Read straight off the intention axis, and no longer narrowed by what they
    have since watched: the two are independent, so a series finished last year
    and put back on the list to rewatch belongs on both. Taking it off the list
    is the member's own gesture, which the interface offers rather than performs.
    """
    return _dated(user, watchlisted_shows(user))
