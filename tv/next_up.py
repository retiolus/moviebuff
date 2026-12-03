"""Which episode a member watches next, for every series under way, in one read."""

from __future__ import annotations

from dataclasses import dataclass

from django.utils import timezone

from .models import TvEpisode, TvSeason, TvWatch
from .selectors import progress_includes_specials, watched_moments

# TMDB's word for a series with nothing more to come.
FINISHED = ("Ended", "Canceled")


@dataclass(frozen=True)
class NextUp:
    """Where a member picks a series up: ``episode``, or ``season`` when never opened.

    ``behind`` stops at the first season never opened: nothing is catalogued past it.
    """

    episode: TvEpisode | None
    season: TvSeason | None
    behind: int


@dataclass
class _Slot:
    """One episode in airing order, or a whole season nobody has opened yet."""

    season_id: int
    episode_id: int | None
    episodes: int
    seen: bool
    out: bool
    special: bool = False


def next_up(user, show_ids) -> dict[int, NextUp]:
    """Map each series to where ``user`` picks it up, when anything is out.

    The first episode out and unseen after the furthest seen; a skipped one returns only when
    nothing lies past it.
    """
    picked = {}
    for show_id, slots in _slots(user, show_ids).items():
        ahead = _ahead(slots)
        if ahead:
            picked[show_id] = (ahead[0], sum(slot.episodes for slot in ahead))
    episode_rows = TvEpisode.objects.select_related("season").in_bulk(
        [slot.episode_id for slot, _ in picked.values() if slot.episode_id]
    )
    season_rows = TvSeason.objects.in_bulk(
        [slot.season_id for slot, _ in picked.values() if not slot.episode_id]
    )
    return {
        show_id: NextUp(
            episode=episode_rows.get(slot.episode_id) if slot.episode_id else None,
            season=None if slot.episode_id else season_rows.get(slot.season_id),
            behind=behind,
        )
        for show_id, (slot, behind) in picked.items()
    }


def still_to_watch(user, show) -> list[TvEpisode]:
    """The catalogued episodes :func:`next_up` counts as ``behind``, in order."""
    ids = [slot.episode_id for slot in _ahead(_slots(user, [show.pk]).get(show.pk, []))]
    rows = TvEpisode.objects.select_related("season__show").in_bulk(
        [pk for pk in ids if pk is not None]
    )
    return [rows[pk] for pk in ids if pk in rows]


def season_to_read(user, show) -> TvSeason | None:
    """The season never opened that :func:`next_up` counts for ``show``, if any."""
    ahead = _ahead(_slots(user, [show.pk]).get(show.pk, []))
    if not ahead or ahead[-1].episode_id is not None:
        return None
    return TvSeason.objects.filter(pk=ahead[-1].season_id).first()


def first_episodes(show_ids) -> dict[int, TvEpisode]:
    """Map each series to its first episode, when catalogued and out."""
    today = timezone.localdate()
    firsts = {}
    for episode in TvEpisode.objects.filter(
        season__show_id__in=show_ids, season__season_number=1, episode_number=1
    ).select_related("season__show"):
        season = episode.season
        season_out = _season_out(season.air_date, season.show.status, today)
        if _is_out(episode.air_date, season_out, today):
            firsts[season.show_id] = episode
    return firsts


def _slots(user, show_ids):
    """Map each series to its episodes in airing order, each said seen or not, out or not."""
    show_ids = list(show_ids)
    if not show_ids:
        return {}
    today = timezone.localdate()
    seasons = TvSeason.objects.filter(show_id__in=show_ids)
    if not progress_includes_specials(user):
        seasons = seasons.exclude(season_number=0)
    # Specials last: a series starts at its first episode, not at a making-of.
    season_rows = sorted(
        seasons.values(
            "id", "show_id", "season_number", "air_date", "episode_count", "show__status"
        ),
        key=lambda row: (row["show_id"], row["season_number"] == 0, row["season_number"]),
    )
    claims = watched_moments(user, show_ids)
    episodes = {}
    for pk, season_id, air_date in (
        TvEpisode.objects.filter(season__in=[row["id"] for row in season_rows])
        .order_by("episode_number")
        .values_list("pk", "season_id", "air_date")
    ):
        episodes.setdefault(season_id, []).append((pk, air_date))
    ticked = set(
        TvWatch.objects.filter(user=user, episode__season__show_id__in=show_ids)
        .order_by()
        .values_list("episode_id", flat=True)
    )
    slots = {}
    for row in season_rows:
        claimed = claims.get(("season", row["id"]))
        special = row["season_number"] == 0
        rows = slots.setdefault(row["show_id"], [])
        season_out = _season_out(row["air_date"], row["show__status"], today)
        if episodes.get(row["id"]):
            for pk, air_date in episodes[row["id"]]:
                covered = claimed is not None and (air_date is None or air_date <= claimed)
                out = _is_out(air_date, season_out, today)
                # Past an episode still to air, an undated one is still to air too.
                season_out = season_out and out
                rows.append(_Slot(row["id"], pk, 1, pk in ticked or covered, out, special))
        elif row["air_date"] is not None and row["air_date"] <= today and row["episode_count"]:
            covered = claimed is not None and row["air_date"] <= claimed
            rows.append(_Slot(row["id"], None, row["episode_count"], covered, True, special))
    return slots


def _season_out(air_date, show_status, today):
    """Whether a season is out; an undated one only once its series has ended."""
    return show_status in FINISHED if air_date is None else air_date <= today


def _is_out(air_date, season_out, today):
    """An episode is out on its day; an undated one with its season."""
    return air_date <= today if air_date is not None else season_out


def _ahead(slots):
    """The slots due from where the series is picked up, through the first season never opened."""
    start = _start(slots)
    if start is None:
        return []
    ahead = []
    for slot in slots[start:]:
        if _due(slot):
            ahead.append(slot)
            if slot.episode_id is None:
                break
    return ahead


def _start(slots):
    # Along the run only: a special seen says nothing about how far in the member is.
    furthest = max(
        (index for index, slot in enumerate(slots) if slot.seen and not slot.special), default=-1
    )
    after = next((index for index in range(furthest + 1, len(slots)) if _due(slots[index])), None)
    if after is not None:
        return after
    return next((index for index, slot in enumerate(slots) if _due(slot)), None)


def _due(slot):
    return slot.out and not slot.seen
