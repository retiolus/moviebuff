"""What the accounts a member follows have made of a title.

A title's page already says what a grade comes to twice over: what members here
gave it, and what accounts on other servers gave it. Neither answers the
question a reader actually arrives with, which is not "what does the world
think" but "what did the handful of people whose taste I know think". Those
people are not a third population to average — they are scattered through the
first two, some on this server and some on any other — so the answer cannot be
another column beside the figures. It is a list of names, drawn from the very
rows those figures are taken of.

Every account is read the same way whichever server holds it, because the follow
graph does not tell them apart either: a :class:`~fedi.models.FediFollowing` row
names its target by IRI, and that IRI belongs either to a
:class:`~fedi.models.FediActor` of this server or to a
:class:`~fedi.models.FediRemoteActor` cached from another. One list of ids
therefore narrows five tables of entries without a single join.

What the two halves can honestly say is not the same, and the shape here follows
that rather than papering over it. A member of this server keeps shelves, so
where they stand on a title is a row to be read. A peer keeps none: what reached
us is the entries their account published, and the last one about a title is where
that title stands — the fold :mod:`fedi.shelves` reads a whole account by,
narrowed here to one title. Neither half is asked how far through a series
somebody is, because only one of them could answer: an outbox is not a register,
and a fraction drawn from one would claim a precision nobody has. What both can
say is the furthest episode they have logged, so that is what both say.

Ten queries whatever the count, because a member may follow hundreds of people
and a page draws one of these blocks.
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

# The order the block reads in: what somebody has seen, what they are in the
# middle of, what they gave up on, and last what they only mean to watch. A fact
# before an intention, and the giving-up between the two because it is one of
# each — they did watch it, and they have stopped.
_READING_ORDER = (WATCHED, WATCHING, TvProgress.DROPPED, WATCHLIST)

# One number per tick, so the furthest episode somebody reached is a maximum the
# database can take: the season above, the episode below. Ordering by the two
# columns instead would hand over every tick of every account on the block — a
# long-running series' worth of rows, to draw one line each. Ten thousand,
# because an absolute-numbered series really does reach four figures.
_SEASON_STRIDE = 10_000

# Read once, because both halves of the reach take the same maximum of it.
_PACKED = F("episode__season__season_number") * _SEASON_STRIDE + F("episode__episode_number")

# Where an account that has named no date at all sorts: last, which is not what
# comparing a date against nothing would have decided.
_UNDATED = datetime.min.replace(tzinfo=UTC)

# What a follower reads of a peer's entries: every account read here is one the
# reader follows. An entry sent to a few accounts by name is a message to them,
# not where its author stands for their followers, and never counts here.
_FOR_A_FOLLOWER = (PUBLIC_AUDIENCE, FOLLOWERS_AUDIENCE)


def circle_on(subject, viewer):
    """Return what the accounts ``viewer`` follows have made of ``subject``.

    ``subject`` is a film or any of the three levels of a series; the reader may
    be anybody, including nobody. An empty list is the answer to every question
    that has no answer — signed out, no identity minted, following nobody, or
    following people who have never touched this title — and the page draws no
    block at all rather than a block saying so.

    Mutual follows lead, because "somebody I follow who follows me back" is the
    closest this site has to a friend, and it is the one distinction the follow
    graph can actually draw.
    """
    actor = _reading_as(viewer)
    if actor is None:
        return []
    # A mute keeps the follow and takes the account out of what is read; so does
    # a suspension, through the weeks before the account goes.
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
        # An account we hold no name for cannot be drawn as a row about somebody:
        # a face with nothing in it would be a blank line with a grade on it.
        if not face or not held["state"]:
            continue
        rows.append({**face, "actor_id": actor_id, "mutual": actor_id in mutual, **held})
    # Two passes rather than one key: the moments are datetimes and want a
    # plain reverse, and the ranks above them want none. A stable sort is what
    # makes the second keep what the first decided.
    rows.sort(key=lambda row: _moment(row["when"]), reverse=True)
    rows.sort(key=_in_reading_order)
    return rows


def circle_rating(rows):
    """Return the grade those accounts gave, and how many of them gave one.

    Shaped like every other figure on the ratings card so the block can print it
    the same way. Withheld below two graders: an average of one person is that
    person's grade said twice, and their grade is already on their own row.
    """
    grades = [row["rating"] for row in rows if row["rating"] is not None]
    if len(grades) < 2:
        return None, len(grades)
    return fmean(grades), len(grades)


def followed_places(circle):
    """Return where each account on the block stands in it, by how a page names one.

    Two dictionaries, because a page holds its reviews in two lists that name
    their authors two different ways: a member by the account they signed up
    with, a peer by the IRI of theirs. The two are not interchangeable — two
    servers may each hold a "bob" — so they are kept apart rather than merged
    into one lookup that would answer for the wrong person.
    """
    return (
        {row["username"]: n for n, row in enumerate(circle) if row["is_local"]},
        {row["actor_id"]: n for n, row in enumerate(circle) if not row["is_local"]},
    )


def led_by(rows, places, whose):
    """Return ``rows`` with the accounts on the block at their head, in its order.

    What is left keeps the order it arrived in, because a stable sort is what
    makes "these first" mean only that. Each row is also told whether it is one
    of theirs: an order that explains itself nowhere reads as no order at all,
    and the row is the only place a page can say why it is where it is.
    """
    end = len(places)
    ranked = [(places.get(whose(row), end), _marked(row, whose(row) in places)) for row in rows]
    ranked.sort(key=itemgetter(0))
    return [row for _, row in ranked]


def _marked(row, followed):
    """Say on the row whether the reader follows whoever wrote it.

    A page hands its reviews over as dicts or as the rows they were read from,
    depending on which of the two it happens to draw; one template reads one
    name off either, so both are told the same way. Writing it on a model
    instance writes nothing to the database — it is a note for the page, made
    on the copy the page is about to draw, the way a season is given its count
    of watched episodes on the way to the template.
    """
    if isinstance(row, dict):
        return {**row, "followed": followed}
    row.followed = followed
    return row


def _reading_as(viewer):
    """Return the identity the reader follows people with, or ``None``.

    Deliberately not :func:`fedi.views.acting_actor`, which also asks whether
    the reader publishes. Somebody who switched posting off still follows
    people, and blanking this block for them would answer a question about
    other accounts with a setting about their own.
    """
    if viewer is None or not getattr(viewer, "is_authenticated", False):
        return None
    return getattr(viewer, "fediactor", None)


def _faces(ids):
    """Return how to draw each account, and which member each local one is.

    Two queries whatever the count, and the id decides local from remote by
    which table it was found in rather than by reading the IRI — the same rule
    :func:`fedi.selectors._describe` follows, in the vocabulary a card uses.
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
            # Beside the card's own vocabulary because a page that files its
            # reviews under a member's account needs the account back.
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

    # Newest viewing first, so a member's first row settles where the film stands
    # and which day it was seen. Their older rows are still read, because a
    # rewatch logged without a grade does not undo the last grade they gave it.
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
        # A review is a viewing, so an account whose viewing never reached us but
        # whose review did still stands as having seen the film.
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
        # A standing outranks an intention, and it is the only row that can say
        # somebody stopped: dropped is a fact about what happened, which is the
        # axis TvProgress holds and TvWatchlist has no word for.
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
        # An entry naming no standing but carrying a grade or words is still
        # somebody saying they watched the thing.
        held["state"] = WIRE_STATE_DISPLAY.get(row["watch_state"]) or WATCHED
        _peer_said(held, row)

    _gave_up(standing, subject, ids)
    _reached(standing, subject, by_user, ids)
    return standing


def _gave_up(standing, subject, ids):
    """Say where a peer stands on a series they only ever logged episodes of.

    Their episode entries carry it — an episode is atomic, so its own standing is
    "complete" whatever the series is doing, and what the series is doing rides
    beside it. Without reading that, somebody who watched three episodes and gave
    up read here as somebody still watching, because logged episodes was all this
    had to go on.

    An entry about the series itself is the more direct statement and keeps its
    say; this only answers where nothing else did. The episodes are the ones
    under the subject, so a season's page is told about that season and a
    series' page about the series.
    """
    under = _under(subject)
    if under is None:
        return
    # The entry published last, one per account, and still the one query it costs
    # whatever they have logged. Not the last one stored: a collection is read
    # newest first, so backfilling a peer files their oldest entry under the
    # highest id, and a series somebody gave up on and came back to finish read
    # here as abandoned. An entry carrying no moment — a note written before entries
    # carried one — sorts behind every dated one, and of two entries naming the
    # same instant the row stored last settles it.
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

    A member's newest viewing is read first, so the row that arrives second is
    an older one — it says nothing new about where the film stands and must not
    move the day back.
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

    Oldest first, so the last thing an account said about the title is what
    stands: a film wished for and then watched has left the watchlist.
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

    The review is the richer of the two records — it is where the grade and the
    text are — so it wins those. Where the title stands stays the entry's answer,
    which is the one that took every later entry into account.
    """
    if row["rating"] is not None:
        held["rating"] = row["rating"]
    held["review"] = row["review"]
    held["permalink"] = row["url"] or row["ap_id"]
    if held["when"] is None:
        held["when"] = row["watched_date"] or row["published"]


def _reached(standing, subject, by_user, ids):
    """Say how far into the series each account on the block has got, in episodes they logged.

    The furthest episode, never a fraction: only a member of this server has
    every tick recorded here, and quoting a proportion for a peer would turn the
    part of their history that happens to have arrived into the whole of it.

    Always as far as the whole series, whichever of its pages the block is on:
    "up to S01E06" on season one's page, for somebody already into season three,
    read as somebody who stopped there. Who is on the block is still the page's
    to say — an account appears for an episode logged under it — and the badge
    and the grade beside them stay the page's own.

    An account that has logged episodes and said nothing about the subject is
    watching it. Said of a peer that is a reading rather than a record, and the
    line beside it shows its working; where their entries do say how the series is
    going, :func:`_gave_up` has already said it and this leaves it alone.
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

    An episode has nothing below it, and so has no distance into anything to
    report: it is the thing itself.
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

    A peer says which *day* it watched something and this server says which
    moment, and the two land in the same column of the same list. A day is not a
    moment, so it becomes one — the same conversion :func:`fedi.cards.note_moment`
    makes on the way in, for the same reason.
    """
    if isinstance(when, datetime):
        return when
    if isinstance(when, date):
        return datetime.combine(when, time.min, tzinfo=UTC)
    return _UNDATED
