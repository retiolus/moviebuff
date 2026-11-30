"""What the accounts a member follows have made of a title.

A peer keeps no shelves: its last entry about a title is where it stands, with no fraction quoted.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, time
from operator import itemgetter
from statistics import fmean

from django.db.models import Count, F, Max, Q, Window
from django.db.models.functions import Coalesce, RowNumber

from fedi.audience import FOLLOWERS_AUDIENCE, PUBLIC_AUDIENCE
from fedi.cards import local_author, remote_author
from fedi.models import (
    FediActor,
    FediFollower,
    FediFollowing,
    FediRemoteActivity,
    FediRemoteActor,
    FediRemoteReview,
    blocked_accounts,
)
from fedi.selectors import newest_per_note
from fedi.services.accounts import SUSPEND, without_removed
from fedi.services.tv import WIRE_STATE_DISPLAY, episode_code
from moviebuff.shelves import WATCHED, WATCHING, WATCHLIST
from moviebuff.viewing_dates import NEWEST_FIRST
from moviebuff.visibility import FOR_A_FOLLOWER
from movies.models import Movie, Watched, Watchlist
from tv.models import (
    FediRemoteTvReview,
    TvEpisode,
    TvProgress,
    TvSeason,
    TvShow,
    TvWatch,
    TvWatchlist,
    container_field,
    subject_field,
)

# The order the block reads in: seen, in progress, given up, then only meant to watch.
_READING_ORDER = (WATCHED, WATCHING, TvProgress.DROPPED, WATCHLIST)

# One number per tick (season above, episode below) so the database can take a maximum, not every
# tick. Ten thousand: an absolute-numbered series reaches four figures.
_SEASON_STRIDE = 10_000

_PACKED = F("episode__season__season_number") * _SEASON_STRIDE + F("episode__episode_number")

# An account with no date sorts last.
_UNDATED = datetime.min.replace(tzinfo=UTC)

# What a follower reads of a peer's entries; an entry sent to accounts by name never counts here.
_FOR_A_FOLLOWER = (PUBLIC_AUDIENCE, FOLLOWERS_AUDIENCE)


def circle_on(subject, viewer):
    """Return what the accounts ``viewer`` follows have made of ``subject``.

    ``subject`` is a film or series level; empty means no block is drawn. Mutual follows lead.
    """
    actor = _reading_as(viewer)
    if actor is None:
        return []
    # A mute keeps the follow and takes the account out of what is read; so does a suspension.
    follows = list(
        actor.following.filter(state=FediFollowing.ACCEPTED)
        .exclude(remote_actor_id__in=actor.mutes.values("remote_actor_id"))
        .exclude(remote_actor_id__in=blocked_accounts(SUSPEND))
    )
    if not follows:
        return []

    ids = [row.remote_actor_id for row in follows]
    faces, by_user = _faces(ids)
    mutual = set(
        actor.followers.filter(state=FediFollower.ACCEPTED, remote_actor_id__in=ids).values_list(
            "remote_actor_id", flat=True
        )
    )

    if isinstance(subject, Movie):
        standing = _on_film(subject, by_user, ids)
    else:
        standing = _on_series(subject, by_user, ids)

    rows = []
    for actor_id, held in standing.items():
        face = faces.get(actor_id)
        # An account we hold no name for cannot be drawn as a row.
        if not face or not held["state"]:
            continue
        rows.append({**face, "actor_id": actor_id, "mutual": actor_id in mutual, **held})
    # Two passes: moments want a plain reverse, ranks none; a stable sort keeps the first decision.
    rows.sort(key=lambda row: _moment(row["when"]), reverse=True)
    rows.sort(key=_in_reading_order)
    return rows


def circle_rating(rows):
    """Return the grade those accounts gave, and how many of them gave one.

    Withheld below two graders: the average of one person is their own grade, already on their row.
    """
    grades = [row["rating"] for row in rows if row["rating"] is not None]
    if len(grades) < 2:
        return None, len(grades)
    return fmean(grades), len(grades)


def followed_places(circle):
    """Return where each account on the block stands in it, by how a page names one.

    Two dictionaries: members by username, peers by IRI; two servers may hold a "bob".
    """
    return (
        {row["username"]: n for n, row in enumerate(circle) if row["is_local"]},
        {row["actor_id"]: n for n, row in enumerate(circle) if not row["is_local"]},
    )


def led_by(rows, places, whose):
    """Return ``rows`` with the accounts on the block at their head, in its order.

    The sort is stable; each row is told whether it is one of theirs, so the order explains itself.
    """
    end = len(places)
    ranked = [(places.get(whose(row), end), _marked(row, whose(row) in places)) for row in rows]
    ranked.sort(key=itemgetter(0))
    return [row for _, row in ranked]


def _marked(row, followed):
    """Say on the row whether the reader follows whoever wrote it.

    Rows are dicts or model instances; setting it on an instance writes nothing to the database.
    """
    if isinstance(row, dict):
        return {**row, "followed": followed}
    row.followed = followed
    return row


def _reading_as(viewer):
    """Return the identity the reader follows people with, or ``None``.

    Not :func:`fedi.views.acting_actor`: someone who switched posting off still follows people.
    """
    if viewer is None or not getattr(viewer, "is_authenticated", False):
        return None
    return getattr(viewer, "fediactor", None)


def _faces(ids):
    """Return how to draw each account, and which member each local one is.

    Two queries; the table an id is found in, not its IRI, says local from remote.
    """
    faces = {}
    by_user = {}
    for actor in FediActor.objects.filter(actor_id__in=ids).select_related(
        "user", "user__userprofile"
    ):
        profile = getattr(actor.user, "userprofile", None)
        faces[actor.actor_id] = {
            **local_author(
                actor.user.username,
                display_name=getattr(profile, "display_name", ""),
                avatar=getattr(profile, "avatar_url", "") or "",
            ),
            # A page that files reviews under a member's account needs the account back.
            "username": actor.user.username,
        }
        by_user[actor.user_id] = actor.actor_id
    for peer in FediRemoteActor.objects.filter(id__in=ids):
        faces[peer.id] = {
            **remote_author(
                peer.id,
                peer.username,
                display_name=peer.display_name,
                avatar=peer.avatar_url,
            ),
            "username": peer.username,
        }
    return faces, by_user


def _held(state, when, *, permalink="", rating=None, review="", reached=""):
    """Return the shape one account's standing on a title is filled into."""
    return {
        "state": state,
        "when": when,
        "rating": rating,
        "review": review,
        "permalink": permalink,
        "reached": reached,
    }


def _on_film(movie, by_user, ids):
    """Return where each followed account stands on a film, keyed by actor id."""
    standing = {}

    for row in (
        Watchlist.objects.live()
        .filter(visibility__in=FOR_A_FOLLOWER)
        .filter(movie=movie, user_id__in=by_user)
        .values("user_id", "added_date", "ap_object_id")
    ):
        standing[by_user[row["user_id"]]] = _held(
            WATCHLIST, row["added_date"], permalink=row["ap_object_id"]
        )

    # Newest first so the first row settles the day; older rows still count, as a rewatch without a
    # grade keeps the last grade.
    for row in (
        Watched.objects.filter(movie=movie, user_id__in=by_user, visibility__in=FOR_A_FOLLOWER)
        .order_by(*NEWEST_FIRST)
        .values("user_id", "watched_date", "rating", "review", "ap_object_id")
    ):
        held = _seen_by(standing, by_user[row["user_id"]], row["watched_date"], row)
        _also_said(held, row)

    _peer_entries(standing, FediRemoteActivity.objects.filter(movie=movie), ids)

    said = set()
    for row in (
        without_removed(
            FediRemoteReview.objects.filter(
                movie=movie, remote_actor_id__in=ids, audience__in=_FOR_A_FOLLOWER
            ),
            "ap_id",
            as_minted=True,
        )
        .order_by(F("published").desc(nulls_last=True), "-pk")
        .values("remote_actor_id", "rating", "review", "watched_date", "published", "url", "ap_id")
    ):
        if row["remote_actor_id"] in said:
            continue
        said.add(row["remote_actor_id"])
        # A review is a viewing: an account whose review reached us but not its viewing has seen the
        # film.
        held = standing.setdefault(row["remote_actor_id"], _held(WATCHED, None))
        _peer_said(held, row)

    return standing


def _on_series(subject, by_user, ids):
    """Return where each followed account stands on a show, season or episode."""
    standing = {}
    field = subject_field(subject)

    if not isinstance(subject, TvEpisode):
        held = container_field(subject)
        for row in (
            TvWatchlist.objects.live()
            .filter(visibility__in=FOR_A_FOLLOWER)
            .filter(user_id__in=by_user, **{held: subject})
            .values("user_id", "added_date", "ap_object_id")
        ):
            standing[by_user[row["user_id"]]] = _held(
                WATCHLIST, row["added_date"], permalink=row["ap_object_id"]
            )
        # A standing outranks an intention, and only it can say somebody stopped (dropped).
        for row in (
            TvProgress.objects.live()
            .filter(visibility__in=FOR_A_FOLLOWER)
            .filter(user_id__in=by_user, **{held: subject})
            .values("user_id", "state", "updated_at", "ap_object_id")
        ):
            standing[by_user[row["user_id"]]] = _held(
                row["state"], row["updated_at"], permalink=row["ap_object_id"]
            )

    for row in (
        TvWatch.objects.filter(
            user_id__in=by_user, visibility__in=FOR_A_FOLLOWER, **{field: subject}
        )
        .order_by(*NEWEST_FIRST)
        .values("user_id", "watched_date", "rating", "review", "ap_object_id")
    ):
        seen = _seen_by(standing, by_user[row["user_id"]], row["watched_date"], row)
        _also_said(seen, row)

    said = set()
    for row in (
        without_removed(
            FediRemoteTvReview.objects.filter(
                remote_actor_id__in=ids, audience__in=_FOR_A_FOLLOWER, **{field: subject}
            ),
            "ap_id",
            as_minted=True,
        )
        .order_by(F("published").desc(nulls_last=True), "-pk")
        .values(
            "remote_actor_id",
            "watch_state",
            "rating",
            "review",
            "watched_date",
            "published",
            "url",
            "ap_id",
        )
    ):
        if row["remote_actor_id"] in said:
            continue
        said.add(row["remote_actor_id"])
        held = standing.setdefault(row["remote_actor_id"], _held("", None))
        # An entry with a grade or words but no standing is still someone saying they watched it.
        held["state"] = WIRE_STATE_DISPLAY.get(row["watch_state"]) or WATCHED
        _peer_said(held, row)

    _gave_up(standing, subject, ids)
    _reached(standing, subject, by_user, ids)
    return standing


def _gave_up(standing, subject, ids):
    """Say where a peer stands on a series they only ever logged episodes of.

    Their episode entries carry it; a series entry keeps its say over this.
    """
    under = _under(subject)
    if under is None:
        return
    # The entry published last, one per account, not the last stored: backfilling files the oldest
    # under the highest id. No moment sorts behind every dated one; the last stored breaks a tie.
    latest = (
        without_removed(
            FediRemoteTvReview.objects.filter(
                remote_actor_id__in=ids, audience__in=_FOR_A_FOLLOWER, **under
            ),
            "ap_id",
            as_minted=True,
        )
        .exclude(stands="")
        .annotate(
            rank=Window(
                expression=RowNumber(),
                partition_by=F("remote_actor_id"),
                order_by=(F("published").desc(nulls_last=True), F("pk").desc()),
            )
        )
        .filter(rank=1)
    )
    for row in latest.values("remote_actor_id", "stands"):
        held = standing.setdefault(row["remote_actor_id"], _held("", None))
        if not held["state"]:
            held["state"] = WIRE_STATE_DISPLAY.get(row["stands"], "")


def _seen_by(standing, who, when, row):
    """Put an account's viewing in ``standing``, or leave the one already there.

    A member's newest viewing is read first, so a later row is older and must not move the day back.
    """
    held = standing.get(who)
    if held is None or held["state"] != WATCHED:
        held = standing[who] = _held(WATCHED, when, permalink=row["ap_object_id"])
    return held


def _also_said(held, row):
    """Fill in a grade or a review from an older viewing that carries one."""
    if held["rating"] is None:
        held["rating"] = row["rating"]
    if not held["review"]:
        held["review"] = row["review"]


def _peer_entries(standing, entries, ids):
    """Read where peers stand from the entries they published about one title.

    Oldest first, so the last thing said stands: a film wished for then watched left the watchlist.
    """
    rows = (
        newest_per_note(
            without_removed(
                entries.filter(
                    remote_actor_id__in=ids,
                    type__in=["Create", "Update"],
                    payload__object__type="Note",
                )
            )
        )
        .filter(action__in=(WATCHED, WATCHING, WATCHLIST), audience__in=_FOR_A_FOLLOWER)
        .annotate(at=Coalesce("marked_at", F("published_at"), F("created_at")))
        .order_by("at", "pk")
        .values("remote_actor_id", "action", "rating", "at")
    )
    for row in rows:
        held = standing.setdefault(row["remote_actor_id"], _held("", None))
        held["state"] = row["action"]
        held["when"] = row["at"]
        if row["rating"] is not None:
            held["rating"] = row["rating"]


def _peer_said(held, row):
    """Lay a peer's own words over the entry that carried them.

    The review wins the grade and text; where the title stands stays the entry's answer.
    """
    if row["rating"] is not None:
        held["rating"] = row["rating"]
    held["review"] = row["review"]
    held["permalink"] = row["url"] or row["ap_id"]
    if held["when"] is None:
        held["when"] = row["watched_date"] or row["published"]


def _reached(standing, subject, by_user, ids):
    """Say how far into the series each account on the block has got, in episodes they logged.

    The furthest episode across the whole series, never a fraction; episodes alone read as watching.
    """
    series = {"episode__season__show": _series_of(subject)}
    here = _on_the_page(subject)

    local = (
        TvWatch.objects.filter(user_id__in=by_user, visibility__in=FOR_A_FOLLOWER, **series)
        .values("user_id")
        .annotate(reached=Max(_PACKED), here=Count("pk", filter=here))
    )
    remote = (
        without_removed(
            FediRemoteTvReview.objects.filter(
                remote_actor_id__in=ids, audience__in=_FOR_A_FOLLOWER, **series
            ),
            "ap_id",
            as_minted=True,
        )
        .values("remote_actor_id")
        .annotate(reached=Max(_PACKED), here=Count("pk", filter=here))
    )
    furthest = [(by_user[row["user_id"]], row) for row in local]
    furthest += [(row["remote_actor_id"], row) for row in remote]

    for who, row in furthest:
        if who not in standing and not row["here"]:
            continue
        held = standing.setdefault(who, _held(WATCHING, None))
        if not held["state"]:
            held["state"] = WATCHING
        held["reached"] = _spelt(row["reached"])


def _series_of(subject):
    if isinstance(subject, TvEpisode):
        return subject.season.show
    if isinstance(subject, TvSeason):
        return subject.show
    return subject


def _on_the_page(subject) -> Q:
    """Match the episode entries that put an account on ``subject``'s block."""
    if isinstance(subject, TvEpisode):
        return Q(episode=subject)
    return Q(**_under(subject))


def _under(subject):
    """Return the filter naming the episodes below a subject, or ``None``.

    An episode has nothing below it.
    """
    if isinstance(subject, TvShow):
        return {"episode__season__show": subject}
    if isinstance(subject, TvSeason):
        return {"episode__season": subject}
    return None


def _spelt(reached):
    """Return the episode a packed number names, spelled the way the site does."""
    if not reached:
        return ""
    season, number = divmod(reached, _SEASON_STRIDE)
    return episode_code(season, number)


def _in_reading_order(row):
    """Sort mutual follows first, and within them by what the account did."""
    said = row["state"]
    return (
        not row["mutual"],
        _READING_ORDER.index(said) if said in _READING_ORDER else len(_READING_ORDER),
    )


def _moment(when):
    """Return an instant to order by, whatever kind of date was recorded.

    A peer says a *day*, this server a moment: a day becomes one (:func:`fedi.cards.note_moment`).
    """
    if isinstance(when, datetime):
        return when
    if isinstance(when, date):
        return datetime.combine(when, time.min, tzinfo=UTC)
    return _UNDATED
