"""Read helpers shared by the views that display federation state."""

from __future__ import annotations

import hashlib
import re
import uuid as uuid_module
from collections.abc import Iterable
from datetime import timedelta
from types import SimpleNamespace
from urllib.parse import urlparse

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.base_user import AbstractBaseUser
from django.contrib.auth.models import AnonymousUser
from django.db.models import Count, Exists, F, Max, Q, QuerySet, Window
from django.db.models.functions import RowNumber, Upper
from django.urls import NoReverseMatch, reverse
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from django.utils.translation import pgettext_lazy

from fedi.audience import (
    FOLLOWERS_AUDIENCE,
    OPEN_VISIBILITIES,
    PUBLIC_AUDIENCE,
    Visibility,
    addressed,
    is_listed,
    narrower,
    reach_of,
    standing_for,
    up_to,
)
from fedi.cards import NO_REACTIONS, local_author, remote_author
from fedi.models import (
    FediActivity,
    FediActor,
    FediBlocking,
    FediBoost,
    FediFollower,
    FediFollowing,
    FediLike,
    FediReaction,
    FediRemoteActivity,
    FediRemoteActor,
    FediRemoteList,
    FediRemovedPost,
    FediReply,
    FediShare,
    blocked_accounts,
    out_of_sight,
    suspended_servers,
)
from fedi.services.accounts import SUSPEND, is_removed, without_removed
from fedi.services.blocks import kept_apart, unseen_by
from fedi.services.domains import is_suspended
from fedi.services.markup import mentioned_names
from fedi.services.pieces import content_warning
from fedi.utils import absolute_url, normalize_ap_id, same_actor
from fedi.utils_actor import actor_of
from fedi.utils_remote import address_spellings, is_local_iri, peer_link, remote_profile_url
from moviebuff.sensitive_titles import TITLE_PATHS, hidden_posts, without_hidden
from moviebuff.visibility import may_read_ours, readable

# How long a pending request keeps refreshing: a locked account can sit pending for days.
FOLLOW_SETTLE_SECONDS = 120

FOLLOW_LIST_PAGE_SIZE = 24

FOLLOWING = "following"
FOLLOWERS = "followers"
REQUESTS = "requests"

_UNKNOWN = object()

# The two shapes a post of ours is addressed by: the note and its activity, both minted from a UUID.
_OUR_NOTE = re.compile(r"^/notes/([0-9a-fA-F-]{36})$")
_OUR_ACTIVITY = re.compile(r"^/activities/([0-9a-fA-F-]{36})$")


def _our_path(url: str) -> str:
    """Return the path an address points at on this server, or "" for elsewhere."""
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https"):
        return ""
    here = urlparse(settings.ACTIVITYPUB_DOMAIN).netloc.lower()
    return parsed.path.rstrip("/") if parsed.netloc.lower() == here else ""


def _minted(name: str, raw: str) -> str:
    """Return the address this server would mint for that identifier, or "".

    A UUID has one canonical spelling however it was pasted; look it up under ours.
    """
    try:
        canonical = uuid_module.UUID(raw)
    except (AttributeError, TypeError, ValueError):
        return ""
    return absolute_url(reverse(name, args=[canonical]))


def _ours(path: str, reader) -> str | None:
    """Return the page one of our own addresses opens for ``reader``, if it opens one."""
    match = _OUR_NOTE.match(path)
    if match:
        note_id = _minted("note_object", match.group(1))
        stored = (
            FediActivity.objects.filter(object_id=note_id, deleted_at__isnull=True)
            .select_related("actor__user")
            .order_by("-created_at")
            .first()
            if note_id
            else None
        )
        return urlparse(note_id).path if stored and may_read_ours(reader, stored) else None
    match = _OUR_ACTIVITY.match(path)
    if not match:
        return None
    activity_id = _minted("activity", match.group(1))
    published = (
        FediActivity.objects.filter(ap_id=activity_id, deleted_at__isnull=True)
        .select_related("actor__user")
        .first()
        if activity_id
        else None
    )
    if not published or not may_read_ours(reader, published):
        return None
    note = urlparse(published.object_id).path.rstrip("/")
    # An activity carrying no note of ours (a Like, a Follow) is not a post.
    return note if _OUR_NOTE.match(note) else None


def post_page_for(url: str, *, reader: AbstractBaseUser | AnonymousUser | None) -> str | None:
    """Return the page here that opens the post at ``url`` for ``reader``, if there is one.

    Nothing is fetched; an unreadable post has no page, so a search reveals nothing held.
    """
    # Both pages are served only where federation is on.
    if not settings.ACTIVITYPUB_ENABLED:
        return None
    spellings = address_spellings(url)
    if not spellings:
        return None
    for spelling in spellings:
        path = _our_path(spelling)
        if path:
            return _ours(path, reader)
    received = (
        FediRemoteActivity.objects.filter(Q(object_id__in=spellings) | Q(ap_id__in=spellings))
        .order_by("-created_at")
        .first()
        # Unindexed and asked last: the address is inside the payload.
        or FediRemoteActivity.objects.filter(payload__object__url__in=spellings)
        .order_by("-created_at")
        .first()
    )
    if received is None:
        return None
    standing = standing_post(received)
    return reverse("remote_note", args=[received.id]) if may_read_post(reader, standing) else None


def standing_post(row: FediRemoteActivity) -> FediRemoteActivity:
    """Return the post that stands for ``row``'s note: the last one stored about it.

    Who may read the note is decided on that one: a narrowed post is narrowed for both.
    """
    if not row.object_id:
        return row
    return (
        FediRemoteActivity.objects.filter(object_id=row.object_id)
        .select_related("remote_actor")
        .order_by("-created_at")
        .first()
        or row
    )


def newest_per_note(qs):
    """Narrow ``qs`` to one activity per note: the last one stored about it.

    The last stored, not the latest ``published``: a peer may send an edit before its post.
    """
    known = qs.exclude(object_id="")
    # values() before annotate() makes the GROUP BY; the trailing values() makes it usable in an IN.
    keep = known.order_by().values("object_id").annotate(newest=Max("id")).values("newest")
    return known.filter(id__in=keep)


def posts_held(
    note_ids: Iterable[str], *, reader: AbstractBaseUser | AnonymousUser | None
) -> dict[str, dict]:
    """Return what this server holds about each of those posts that ``reader`` may read.

    Peers' table first, ours second (ours wins); oldest first, so a later edit is kept.
    """
    note_ids = {note_id for note_id in note_ids if note_id}
    if not note_ids:
        return {}

    held: dict[str, dict] = {}
    peers = FediRemoteActivity.objects.filter(object_id__in=note_ids, type__in=["Create", "Update"])
    for row in (
        without_hidden(readable_posts(newest_per_note(peers), reader), reader, TITLE_PATHS)
        .order_by("created_at")
        .values(
            "id",
            "object_id",
            "payload",
            "remote_actor__id",
            "remote_actor__username",
            "remote_actor__display_name",
            "remote_actor__avatar_url",
            "audience",
            "listed",
        )
    ):
        held[row["object_id"]] = {
            "note": (row["payload"] or {}).get("object") or {},
            "author": remote_author(
                row["remote_actor__id"],
                row["remote_actor__username"],
                display_name=row["remote_actor__display_name"] or "",
                avatar=row["remote_actor__avatar_url"] or "",
            ),
            "href": reverse("remote_note", args=[row["id"]]),
            "by": row["remote_actor__id"],
            "visibility": reach_of(row["audience"], listed=row["listed"]),
        }
    ours = without_hidden(
        FediActivity.objects.filter(
            readable(reader, owner="actor__user"),
            object_id__in=note_ids,
            type__in=["Create", "Update"],
            deleted_at__isnull=True,
        ),
        reader,
        TITLE_PATHS,
        owner="actor__user",
    )
    if (actor := actor_of(reader)) is not None:
        ours = ours.exclude(out_of_sight(actor, "actor__actor_id", muted_too=False))
    if suspended := blocked_accounts(SUSPEND):
        ours = ours.exclude(actor__actor_id__in=suspended)
    for row in ours.order_by("created_at").values(
        "object_id",
        "payload",
        "actor__user__username",
        "actor__user__userprofile__display_name",
        "actor__user__userprofile__avatar_url",
        "visibility",
    ):
        held[row["object_id"]] = {
            "note": (row["payload"] or {}).get("object") or {},
            "author": local_author(
                row["actor__user__username"],
                display_name=row["actor__user__userprofile__display_name"] or "",
                avatar=row["actor__user__userprofile__avatar_url"] or "",
            ),
            "href": row["object_id"],
            "by": "",
            "visibility": row["visibility"],
        }
    return held


def panel_id_for(target_actor_id: str) -> str:
    """Return the DOM id of the button that acts on ``target_actor_id``.

    One id per account: a shared id makes HTMX redraw the first row; stable across the POST.
    """
    digest = hashlib.blake2s(target_actor_id.encode("utf-8"), digest_size=6).hexdigest()
    return f"follow-{digest}"


def following_for(viewer, target_actor_id: str) -> FediFollowing | None:
    """Return ``viewer``'s relationship row towards ``target_actor_id``."""
    if viewer is None or not viewer.is_authenticated or not target_actor_id:
        return None
    actor = getattr(viewer, "fediactor", None)
    if actor is None:
        return None
    return actor.following.filter(remote_actor_id=target_actor_id).first()


def follow_offer(
    viewer,
    actor_id: str,
    handle: str,
    *,
    next_url: str = "",
    relation=_UNKNOWN,
    approves: object = _UNKNOWN,
):
    """Return the follow button for an account named only by its id and handle.

    ``None`` when there is nobody to offer it to or the handle cannot be addressed.
    """
    if viewer is None or not getattr(viewer, "is_authenticated", False) or not actor_id:
        return None
    # "@name" for one of ours, "@name@host" for a peer's; the id says which.
    parts = (handle or "").lstrip("@").split("@")
    username = parts[0] if parts and parts[0] else ""
    if not username:
        return None
    if is_local_iri(actor_id):
        if username == getattr(viewer, "username", ""):
            return None
        args, names = [username], ("follow_user", "unfollow_user", "follow_state_user")
    else:
        host = parts[1] if len(parts) > 1 and parts[1] else urlparse(actor_id).hostname or ""
        if not host:
            return None
        args = [host, username]
        names = ("follow_remote", "unfollow_remote", "follow_state_remote")
    try:
        follow_url, unfollow_url, state_url = (reverse(name, args=args) for name in names)
    except NoReverseMatch:
        return None
    return follow_panel(
        viewer,
        actor_id,
        follow_url=follow_url,
        unfollow_url=unfollow_url,
        state_url=state_url,
        handle=handle,
        next_url=next_url,
        live=False,
        relation=relation,
        approves=approves,
    )


def relations_of(viewer, target_actor_ids) -> dict:
    """Return ``viewer``'s relationship with each id, in a single query."""
    if viewer is None or not viewer.is_authenticated:
        return {}
    actor = getattr(viewer, "fediactor", None)
    if actor is None:
        return {}
    return {
        row.remote_actor_id: row
        for row in actor.following.filter(remote_actor_id__in=list(target_actor_ids))
    }


# Said to the sender of a stuck request: whose side the trouble is on, never a host or status code.
FOLLOW_TROUBLE = {
    FediFollowing.NO_SUCH_ACCOUNT: _("There is no account by that name."),
    FediFollowing.SERVER_SILENT: _("Their server has not answered."),
    FediFollowing.SERVER_REFUSED: _("Their server would not take the request."),
    FediFollowing.DELIVERY_STOPPED: _(
        "This server's moderators have stopped deliveries to theirs for now."
    ),
}


def follow_trouble(last_error: str) -> dict:
    """Say what is wrong with a stuck request, and whether it is still running.

    Anything outside the vocabulary shows nothing: a row may hold free text.
    """
    if not last_error:
        return {"trouble": "", "still_trying": False}
    still_trying = not last_error.startswith(FediFollowing.GAVE_UP)
    reason = last_error.removeprefix(FediFollowing.GAVE_UP)
    return {"trouble": FOLLOW_TROUBLE.get(reason, ""), "still_trying": still_trying}


def follow_panel(
    viewer,
    target_actor_id: str,
    *,
    follow_url: str,
    unfollow_url: str,
    state_url: str,
    handle: str = "",
    next_url: str = "",
    live: bool = True,
    relation=_UNKNOWN,
    approves: object = _UNKNOWN,
) -> dict:
    """Return the context the follow button needs to render its three states.

    ``live`` is off on pages of many buttons; ``relation`` and ``approves`` save queries.
    """
    if relation is _UNKNOWN:
        following = following_for(viewer, target_actor_id)
    else:
        following = relation
    state = following.state if following else None
    is_pending = state == FediFollowing.PENDING
    settling = False
    if is_pending and live:
        settling = following.created_at > timezone.now() - timedelta(seconds=FOLLOW_SETTLE_SECONDS)
    return {
        "panel_id": panel_id_for(target_actor_id),
        "state": state,
        "is_following": state == FediFollowing.ACCEPTED,
        "is_pending": is_pending,
        "is_settling": settling,
        **follow_trouble(following.last_error if following else ""),
        "follow_url": follow_url,
        "unfollow_url": unfollow_url,
        "state_url": state_url,
        "handle": handle,
        "next_url": next_url,
        "can_act": viewer is not None and viewer.is_authenticated,
        # Asked only where the button says something about it.
        "approves": (
            False
            if state == FediFollowing.ACCEPTED
            else approves_followers(target_actor_id)
            if approves is _UNKNOWN
            else approves
        ),
    }


def account_controls(viewer, target_actor_id: str) -> dict:
    """Return what the Block and Mute controls on an account's page need, in one query.

    ``blocked_by``: that account blocked the viewer; ``apart``: a block either way.
    """
    actor = actor_of(viewer)
    if actor is None or not target_actor_id or same_actor(target_actor_id, actor.actor_id):
        return {
            "can_act": False,
            "account": target_actor_id,
            "blocked": False,
            "blocked_by": False,
            "muted": False,
            "apart": False,
        }
    standing = (
        FediActor.objects.filter(pk=actor.pk)
        .annotate(
            blocked=Exists(actor.blocks.filter(remote_actor_id=target_actor_id)),
            muted=Exists(actor.mutes.filter(remote_actor_id=target_actor_id)),
            blocked_here=Exists(
                FediBlocking.objects.filter(
                    actor__actor_id=target_actor_id, remote_actor_id=actor.actor_id
                )
            ),
            blocked_there=Exists(actor.blocked_by.filter(remote_actor_id=target_actor_id)),
        )
        .values("blocked", "muted", "blocked_here", "blocked_there")
        .get()
    )
    blocked_by = standing.pop("blocked_here") | standing.pop("blocked_there")
    return {
        "can_act": True,
        "account": target_actor_id,
        "blocked_by": blocked_by,
        "apart": standing["blocked"] or blocked_by,
        **standing,
    }


def kept_apart_rows(actor) -> dict[str, list[dict]]:
    """Describe the accounts a member blocked, and the ones they muted, newest first."""
    if actor is None:
        return {"blocked": [], "muted": []}
    return {
        "blocked": _describe(list(actor.blocks.all())),
        "muted": _describe(list(actor.mutes.all())),
    }


def described_account(actor_id: str) -> dict:
    """Put a name and a face on one account, as a list of them would."""
    return _describe([SimpleNamespace(remote_actor_id=actor_id)])[0]


def moviebuff_hosts() -> frozenset[str]:
    """Return the servers of the accounts known here that run MovieBuff."""
    return frozenset(
        FediRemoteActor.objects.filter(is_moviebuff=True)
        .order_by()
        .values_list("host", flat=True)
        .distinct()
    )


def approves_followers(actor_id: str) -> bool:
    """Whether the account at ``actor_id`` answers each follow itself."""
    return approvals_of([actor_id]).get(actor_id, False)


def approvals_of(actor_ids: Iterable[str]) -> dict[str, bool]:
    """Say, for each of those accounts, whether it answers each follow itself."""
    ids = set(actor_ids)
    local = {actor_id for actor_id in ids if is_local_iri(actor_id)}
    found = dict(
        FediActor.objects.filter(actor_id__in=local).values_list(
            "actor_id", "user__userprofile__approves_followers"
        )
    )
    found.update(
        FediRemoteActor.objects.filter(id__in=ids - local).values_list("id", "approves_followers")
    )
    return {actor_id: bool(found.get(actor_id)) for actor_id in ids}


def follow_counts(actor, *, include_pending: bool = False) -> dict:
    """Return how many accounts ``actor`` follows, is followed by, and is asked by.

    Requests are counted only with ``include_pending``: they are the member's own business.
    """
    if actor is None:
        return {FOLLOWING: 0, FOLLOWERS: 0, REQUESTS: 0}
    states = [FediFollowing.ACCEPTED]
    if include_pending:
        states.append(FediFollowing.PENDING)
    following, followers = _without_the_suspended(actor)
    return {
        FOLLOWING: following.filter(state__in=states).count(),
        FOLLOWERS: followers.filter(state=FediFollower.ACCEPTED).count(),
        REQUESTS: followers.filter(state=FediFollower.PENDING).count() if include_pending else 0,
    }


def _without_the_suspended(actor) -> tuple[QuerySet, QuerySet]:
    """Return whom ``actor`` follows and who follows them, suspended accounts left out.

    A follow is kept through the weeks before a suspended account goes, but no page names it.
    """
    suspended = blocked_accounts(SUSPEND)
    return (
        actor.following.exclude(remote_actor_id__in=suspended),
        actor.followers.exclude(remote_actor_id__in=suspended),
    )


def follow_rows(actor, kind: str, *, include_pending: bool = False) -> list[dict]:
    """Describe the accounts on one side of ``actor``'s relationships.

    ``kind`` is :data:`FOLLOWING`, :data:`FOLLOWERS` or :data:`REQUESTS`; the latter show to both.
    """
    if actor is None:
        return []
    following, followers = _without_the_suspended(actor)
    if kind == FOLLOWING:
        states = [FediFollowing.ACCEPTED]
        if include_pending:
            states.append(FediFollowing.PENDING)
        rows = list(following.filter(state__in=states))
    elif kind == REQUESTS:
        rows = list(followers.filter(state=FediFollower.PENDING).order_by("-created_at", "-pk"))
    else:
        rows = list(followers.filter(state=FediFollower.ACCEPTED).order_by("-created_at", "-pk"))
    return _describe(rows)


def _describe(rows) -> list[dict]:
    """Put a name and a face on each relationship, in two queries whatever the count."""
    ids = {row.remote_actor_id for row in rows}
    local = {
        a.actor_id: a
        for a in FediActor.objects.filter(actor_id__in=ids).select_related(
            "user", "user__userprofile"
        )
    }
    remote = {a.id: a for a in FediRemoteActor.objects.filter(id__in=ids)}
    return [
        _describe_one(row, local.get(row.remote_actor_id), remote.get(row.remote_actor_id))
        for row in rows
    ]


def _describe_one(row, local_actor, remote_actor) -> dict:
    """Return what a list needs to show one account and act on it."""
    actor_id = row.remote_actor_id
    if local_actor is not None:
        user = local_actor.user
        profile = getattr(user, "userprofile", None)
        return {
            "actor_id": actor_id,
            "is_local": True,
            "known": True,
            "actionable": True,
            "username": user.username,
            "host": "",
            "handle": f"@{user.username}",
            "display_name": profile.name if profile else user.username,
            "url": reverse("actor", args=[user.username]),
            "avatar_url": getattr(profile, "avatar_url", "") or "",
            "approves": bool(getattr(profile, "approves_followers", False)),
        }

    username, host = _handle_of(actor_id)
    display_name = ""
    avatar_url = ""
    if remote_actor is not None:
        username = remote_actor.username or username
        host = remote_actor.host or host
        display_name = remote_actor.display_name
        avatar_url = remote_actor.avatar_url
    # A follower row carries what the other server said of itself, all we have for an unknown
    # account.
    display_name = display_name or getattr(row, "display_name", "") or username
    avatar_url = avatar_url or getattr(row, "avatar_url", "")
    # An IRI with no name, or a name no address can hold, has no follow URL; removal needs neither.
    url = remote_profile_url(host, username) if username and host else ""
    return {
        "actor_id": actor_id,
        "is_local": False,
        "known": remote_actor is not None,
        "actionable": bool(url),
        "username": username,
        "host": host,
        # An account with no name is known by its server alone: its address is digits nobody reads.
        "handle": f"@{username}@{host}" if username and host else host or actor_id,
        "display_name": display_name or (_("Unknown account") if host else actor_id),
        "url": url,
        "avatar_url": peer_link(avatar_url),
        "approves": bool(getattr(remote_actor, "approves_followers", False)),
    }


def _handle_of(actor_id: str) -> tuple[str, str]:
    """Return the handle an actor IRI implies, for an account never cached here.

    Takahē and NeoDB write ``/@alice@their.host/``; a digits-only segment (Mastodon) is no name.
    """
    parsed = urlparse(actor_id)
    username = parsed.path.rstrip("/").rsplit("/", 1)[-1].lstrip("@").split("@", 1)[0]
    return ("" if username.isdigit() else username), parsed.hostname or ""


# How many answers a card shows before pointing at the thread.
REPLY_PREVIEW = 2


# Reader and actor are one account, except for a member who turned federation off: reads as
# themselves, acts as nobody (``fedi.views.acting_actor``). What takes both says so with ``reader``.
AS_VIEWER = object()


def _reading(reader, viewer_actor):
    return viewer_actor if reader is AS_VIEWER else reader


def _answers_under(replies: QuerySet, ids) -> tuple[QuerySet, QuerySet]:
    """Live answers to those posts, each with the post it sits ``under``: twice, as an answer to
    an answer of ours on the page is under both.

    A post opening a thread holds the whole thread; an answer, those written to it.
    """
    live = replies.filter(deleted_at__isnull=True)
    return (
        live.filter(parent_note_id__in=ids).annotate(under=F("parent_note_id")),
        live.filter(parent_reply__ap_id__in=ids).annotate(under=F("parent_reply__ap_id")),
    )


def replies_under(
    note_ids, viewer_actor=None, limit: int = REPLY_PREVIEW, *, reader=AS_VIEWER
) -> dict:
    """Return the last few answers to each post on a page, oldest first.

    Cut to size in the database; an answer that is itself a post on the page is left out.
    """
    ids = [note_id for note_id in dict.fromkeys(note_ids) if note_id]
    if not ids:
        return {}
    newest = Window(
        RowNumber(),
        partition_by=[F("under")],
        order_by=[F("published").desc(), F("id").desc()],
    )
    rows = [
        reply
        for answers in _answers_under(
            FediReply.objects.readable_by(_reading(reader, viewer_actor)), ids
        )
        for reply in answers.exclude(ap_id__in=ids)
        .annotate(rank=newest)
        .filter(rank__lte=limit)
        .order_by("under", "published", "id")
    ]
    strip_replies(rows, viewer_actor)
    under: dict = {}
    for reply in rows:
        under.setdefault(reply.under, []).append(reply)
    return under


def reply_author(reply) -> dict:
    """How an answer names whoever wrote it: name, handle, avatar, and page.

    The page is always on this server, never the peer's stored address; one of ours stays as stored.
    """
    actor_id = reply.author_actor_id or ""
    name = reply.author_display_name or reply.author_username or ""
    if not actor_id or is_local_iri(actor_id):
        return {
            "name": name,
            "handle": f"@{reply.author_username}" if reply.author_username else "",
            "url": reply.author_profile_url,
            "avatar": reply.author_avatar_url,
            "is_local": True,
        }
    # The last segment, as every server minting an actor id from a username puts it.
    username = reply.author_username or urlparse(actor_id).path.rstrip("/").rsplit("/", 1)[
        -1
    ].lstrip("@")
    author = remote_author(
        actor_id,
        username,
        display_name=reply.author_display_name,
        avatar=reply.author_avatar_url,
    )
    return {
        **author,
        "name": author.get("name") or name,
        "url": author.get("url") or peer_link(reply.author_profile_url),
    }


def post_pages(note_ids) -> dict[str, str]:
    """Return this server's page for each of those posts, whoever published one.

    One query for a whole thread: an answer has no page and is read at an anchor on its parent's.
    """
    wanted = {note_id for note_id in note_ids if note_id}
    if not wanted:
        return {}
    pages = {note_id: note_id for note_id in wanted if is_local_iri(note_id)}
    elsewhere = wanted - set(pages)
    if elsewhere:
        for row in (
            FediRemoteActivity.objects.filter(object_id__in=elsewhere)
            .order_by("created_at")
            .values("id", "object_id")
        ):
            pages[row["object_id"]] = reverse("remote_note", args=[row["id"]])
    return pages


def reply_counts(note_ids, viewer_actor=None) -> dict[str, int]:
    """Return how many live answers hang from each of those posts, that the viewer may read."""
    wanted = {note_id for note_id in note_ids if note_id}
    if not wanted:
        return {}
    counts: dict[str, int] = {}
    for answers in _answers_under(FediReply.objects.readable_by(viewer_actor), wanted):
        tally = _tallied(answers.values("under").annotate(n=Count("id")), "under")
        for note_id, n in tally.items():
            counts[note_id] = counts.get(note_id, 0) + n
    return counts


# What a row shows for a post nobody touched, or a viewing that published none.
# Every key a strip reads is here: a count the template cannot resolve is a template error.
NO_STRIP = {**NO_REACTIONS, "note_id": "", "permalink": "", "replies": 0}


def strips_for(note_ids, viewer_actor=None, *, reader=AS_VIEWER) -> dict[str, dict]:
    """Return everything a row needs to draw a post's strip, by note id.

    Reactions, answer counts and pages.
    """
    # Asked under the caller's spelling (a review row keeps the peer's id, slash and all), read
    # under the keyed one.
    asked = {note_id: normalize_ap_id(note_id) for note_id in dict.fromkeys(note_ids) if note_id}
    ids = list(dict.fromkeys(asked.values()))
    if not ids:
        return {}
    reactions = reactions_for(ids, viewer_actor)
    answers = reply_counts(ids, _reading(reader, viewer_actor))
    pages = post_pages(ids)
    return {
        given: {
            **NO_STRIP,
            **reactions.get(note_id, {}),
            "note_id": note_id,
            "replies": answers.get(note_id, 0),
            "permalink": pages.get(note_id, ""),
        }
        for given, note_id in asked.items()
    }


def strip_replies(replies, viewer_actor=None) -> None:
    """Hang on each answer what has been put on it, for the whole page at once.

    Whose it is, and whether a moderator removed it, are read off the answer's own author and row.
    """
    if not replies:
        return
    tally = reactions_for([reply.ap_id for reply in replies], viewer_actor)
    removed = set(
        FediRemovedPost.objects.filter(note_id__in=[reply.ap_id for reply in replies]).values_list(
            "note_id", flat=True
        )
    )
    reader = getattr(viewer_actor, "actor_id", "")
    pages = post_pages(reply.parent_note_id for reply in replies)
    for reply in replies:
        reply.removed = reply.ap_id in removed
        reply.reactions = tally.get(reply.ap_id, {})
        reply.mine = bool(reader) and reply.author_actor_id == reader
        reply.author = reply_author(reply)
        page = pages.get(reply.parent_note_id, "")
        # An answer has no page: it is read at an anchor on the page of the post it hangs from.
        reply.permalink = f"{page}#reply-{reply.id}" if page else ""
        reply.origin_url = "" if is_local_iri(reply.ap_id) else peer_link(reply.ap_id)
        # A preview has no thread to be a level of; :func:`flatten_thread` says otherwise.
        reply.level = 1
        reply.answers = ""
        reply.warning = content_warning(reply.raw)


# How deep a thread is drawn before it returns to the margin: past two the words column is narrower
# than the words.
THREAD_INDENT_MAX = 2

# Answers per thread page; the walk that fetches a peer's thread is capped well under this.
THREAD_PAGE_SIZE = 50


def flatten_thread(roots) -> list:
    """Return a thread as one list, depth first, each answer knowing its level.

    Two levels are indented; deeper ones return to the second, naming whom they answer.
    """
    flat: list = []
    stack = [(reply, 1, "") for reply in reversed(list(roots))]
    while stack:
        reply, depth, answered = stack.pop()
        reply.level = min(depth, THREAD_INDENT_MAX)
        reply.answers = answered if depth > THREAD_INDENT_MAX else ""
        flat.append(reply)
        # A removed answer says nothing of itself, its author's name included.
        name = (
            ""
            if getattr(reply, "removed", False)
            else (reply.author_display_name or reply.author_username)
        )
        stack.extend(
            (child, depth + 1, name) for child in reversed(getattr(reply, "child_nodes", []))
        )
    return flat


def names_in_peer_entries(entries) -> dict[str, frozenset[str]]:
    """The accounts each peer's entry names in its note's ``Mention`` tags, keyed by its ``ap_id``.

    Read from the notes kept, the latest edit last, in one query for a page.
    """
    wanted = {normalize_ap_id(entry.ap_id): entry for entry in entries if entry.ap_id}
    if not wanted:
        return {}
    named = {}
    for object_id, author, tags in (
        FediRemoteActivity.objects.filter(object_id__in=wanted)
        .order_by("created_at")
        .values_list("object_id", "remote_actor_id", "payload__object__tag")
    ):
        entry = wanted[object_id]
        if same_actor(author, entry.remote_actor_id):
            named[entry.ap_id] = mentioned_names({"tag": tags})
    return named


def note_address(row) -> str:
    """Return the address of the note a shelf row published, or an empty string.

    Empty for federation off, an import or an old row: no dead link into a conversation.
    """
    note_id = getattr(row, "ap_object_id", "")
    if note_id:
        return note_id
    activity = getattr(row, "activity", None)
    payload = getattr(activity, "payload", None) or {}
    return (payload.get("object") or {}).get("id") or ""


def _tallied(rows, key: str) -> dict:
    return {row[key]: row["n"] for row in rows}


def reply_choices(cap: str) -> list[tuple[str, str]]:
    """The visibilities an answer may take beneath ``cap``, with what each is called.

    An answer always names somebody: its narrowest degree is its named accounts, not a note to self.
    """
    labels = {
        **dict(Visibility.choices),
        Visibility.DIRECT: pgettext_lazy("who may read a post", "Mentioned accounts only"),
    }
    return [(value, labels[value]) for value in up_to(cap)]


def _reach_of_posts(note_ids) -> dict[str, tuple[str, str]]:
    """Map each post, and the post its thread hangs from, to who it was written for.

    ``(visibility, root)`` per note in three queries.
    """
    answers = {
        ap_id: (audience, root, to)
        for ap_id, audience, root, to in FediReply.objects.filter(ap_id__in=note_ids).values_list(
            "ap_id", "audience", "parent_note_id", "raw__to"
        )
    }
    wanted = {*note_ids, *(root for _audience, root, _to in answers.values() if root)}
    reach = {
        note_id: (reach_of(audience, listed=is_listed({"object": {"to": to}})), root)
        for note_id, (audience, root, to) in answers.items()
    }
    peers = FediRemoteActivity.objects.filter(object_id__in=wanted, type__in=["Create", "Update"])
    for note_id, audience, listed in newest_per_note(peers).values_list(
        "object_id", "audience", "listed"
    ):
        reach[note_id] = (reach_of(audience, listed=listed), reach.get(note_id, ("", ""))[1])
    ours = FediActivity.objects.filter(
        object_id__in=wanted, type__in=["Create", "Update"], deleted_at__isnull=True
    )
    for note_id, visibility in ours.values_list("object_id", "visibility"):
        reach[note_id] = (standing_for(visibility), reach.get(note_id, ("", ""))[1])
    return reach


def reactions_for(note_ids, viewer_actor=None) -> dict:
    """Return, for each post on a page, what has been put on it and by whom.

    Peers Like ours and accounts here Like theirs: both tables are counted and added.
    """
    ids = [note_id for note_id in dict.fromkeys(note_ids) if note_id]
    if not ids:
        return {}

    # An account that cannot post to the fediverse cannot like or boost: it is shown numbers, not
    # controls.
    empty = {
        "likes": 0,
        "shares": 0,
        "liked": False,
        "shared": False,
        "can_act": viewer_actor is not None,
        "open_to_all": True,
        "reply_choices": (),
        "reply_default": Visibility.PUBLIC,
    }
    tally = {note_id: dict(empty) for note_id in ids}

    # A post written for fewer than everyone takes no boost, and an answer reaches no wider
    # (``fedi.services.reactions``).
    reach = _reach_of_posts(ids)
    for note_id in ids:
        own, root = reach.get(note_id, (Visibility.PUBLIC, ""))
        cap = narrower(own, reach[root][0]) if root in reach else own
        tally[note_id]["open_to_all"] = own in OPEN_VISIBILITIES
        tally[note_id]["reply_choices"] = reply_choices(cap)
        # An answer starts as wide as it may be, as on Mastodon; the account's default is about its
        # entries.
        tally[note_id]["reply_default"] = cap

    from_peers = (
        (FediLike, "likes"),
        (FediShare, "shares"),
    )
    gone = blocked_accounts(SUSPEND)
    for model, field in from_peers:
        counted = _tallied(
            model.objects.filter(parent_note_id__in=ids)
            .exclude(actor_id__in=gone)
            .values("parent_note_id")
            .annotate(n=Count("id")),
            "parent_note_id",
        )
        for note_id, total in counted.items():
            if note_id in tally:
                tally[note_id][field] += total

    ours = (
        FediReaction.objects.filter(object_id__in=ids)
        .values("object_id", "kind")
        .annotate(n=Count("id"))
    )
    field_of = {FediReaction.LIKE: "likes", FediReaction.ANNOUNCE: "shares"}
    for row in ours:
        field = field_of.get(row["kind"])
        if field and row["object_id"] in tally:
            tally[row["object_id"]][field] += row["n"]

    if viewer_actor is not None:
        mine = {"liked": FediReaction.LIKE, "shared": FediReaction.ANNOUNCE}
        reacted = FediReaction.objects.filter(actor=viewer_actor, object_id__in=ids).values_list(
            "object_id", "kind"
        )
        for note_id, kind in reacted:
            for field, wanted in mine.items():
                if kind == wanted and note_id in tally:
                    tally[note_id][field] = True
    return tally


def answer_rows(actor_id: str, limit: int, viewer_actor=None, *, about_titles=False) -> list[dict]:
    """Return a peer's answers, shaped like the posts on their page.

    Not kept as posts (``keep_answer_in_thread``), so shaped like :func:`shared_rows`.
    """
    held = FediReply.objects.readable_by(viewer_actor).filter(
        author_actor_id=actor_id, deleted_at__isnull=True
    )
    if about_titles:
        held = held.filter(under_a_post_about_a_title())
    answers = list(held.order_by("-published", "-id")[:limit])
    kept_back = hidden_posts(
        {reply.parent_note_id for reply in answers}, getattr(viewer_actor, "user", None)
    )
    answers = [reply for reply in answers if reply.parent_note_id not in kept_back]
    if not answers:
        return []
    pages = posts_held(
        {reply.parent_note_id for reply in answers}, reader=getattr(viewer_actor, "user", None)
    )
    return [
        {
            # The note wrapped in the activity that would have carried it: the shape a card is read
            # from.
            "payload": {"type": "Create", "object": reply.raw or {}},
            "at": reply.published,
            "audience": reply.audience,
            "listed": is_listed({"object": reply.raw or {}}),
            # Read where it was said: on its parent's page, at its own anchor.
            "local_url": _anchor_in(pages.get(reply.parent_note_id), reply.id),
        }
        for reply in answers
    ]


def under_a_post_about_a_title() -> Q:
    """Answers in a conversation that began from a post naming a film or a series.

    An answer is kept under the post its thread hangs from, which says whether it is about a title.
    """
    return Q(
        parent_note_id__in=FediActivity.objects.filter(about_a_title=True).values("object_id")
    ) | Q(
        parent_note_id__in=FediRemoteActivity.objects.filter(about_a_title=True).values("object_id")
    )


def _anchor_in(post: dict | None, reply_id: int) -> str:
    """Where an answer is read, given the post this server holds it under."""
    page = (post or {}).get("href", "")
    return f"{page}#reply-{reply_id}" if page else ""


def shared_rows(
    following_ids: Iterable[str],
    limit: int,
    reader: AbstractBaseUser | AnonymousUser | None,
    *,
    about_titles: bool = False,
) -> list[dict]:
    """Return the posts those accounts passed on, shaped like their own posts.

    Left out when the reader follows the author.
    """
    standing = readable_posts(
        newest_per_note(
            FediRemoteActivity.objects.filter(
                type__in=["Create", "Update"], payload__object__type="Note"
            )
        ),
        reader,
    )
    if about_titles:
        standing = standing.filter(about_a_title=True)
    standing = without_hidden(standing, reader, TITLE_PATHS)
    boosts = list(
        unseen_by(
            FediBoost.objects.filter(booster_id__in=following_ids),
            reader,
            "booster__id",
            "activity__remote_actor__id",
        )
        .exclude(activity__remote_actor_id__in=following_ids)
        .filter(activity__object_id__in=standing.values("object_id"))
        .select_related("activity", "activity__remote_actor", "booster")
        .order_by("-created_at")[:limit]
    )
    now = {
        post.object_id: post
        for post in standing.filter(
            object_id__in=[boost.activity.object_id for boost in boosts]
        ).only("object_id", "payload", "audience", "listed")
    }
    return [
        {
            "id": boost.activity_id,
            "payload": now[boost.activity.object_id].payload,
            "audience": now[boost.activity.object_id].audience,
            "listed": now[boost.activity.object_id].listed,
            # When the boost reached us: the passing on is what is new.
            "at": boost.created_at,
            "remote_actor__id": boost.activity.remote_actor_id,
            "remote_actor__username": boost.activity.remote_actor.username,
            "remote_actor__display_name": boost.activity.remote_actor.display_name,
            "remote_actor__avatar_url": boost.activity.remote_actor.avatar_url,
            "shared_by__id": boost.booster_id,
            "shared_by__username": boost.booster.username,
            "shared_by__display_name": boost.booster.display_name,
            "shared_by__avatar_url": boost.booster.avatar_url,
        }
        for boost in boosts
    ]


def audiences_readable_by(user, remote_actor_id: str) -> tuple[str, ...]:
    """Say which of a peer's posts ``user`` may read outside a feed.

    Everyone's, plus followers-only ones for a follower; direct ones: :func:`may_read_direct`.
    """
    actor = actor_of(user)
    if is_suspended(remote_actor_id) or kept_apart(actor, remote_actor_id):
        return ()
    if (
        actor is not None
        and FediFollowing.objects.filter(
            actor=actor, remote_actor_id=remote_actor_id, state=FediFollowing.ACCEPTED
        ).exists()
    ):
        return (PUBLIC_AUDIENCE, FOLLOWERS_AUDIENCE)
    return (PUBLIC_AUDIENCE,)


def may_read_direct(user, payload) -> bool:
    """Whether a post naming its readers one by one names ``user`` among them."""
    actor = actor_of(user)
    return actor is not None and actor.actor_id in addressed(payload)


def may_read_post(user: AbstractBaseUser | AnonymousUser | None, post: FediRemoteActivity) -> bool:
    """Whether ``user`` may read ``post``, a :class:`FediRemoteActivity`.

    What :func:`readable_posts` decides for one post; never one a moderator removed.
    """
    if is_removed(post.object_id):
        return False
    audiences = audiences_readable_by(user, post.remote_actor_id)
    return bool(audiences) and (post.audience in audiences or may_read_direct(user, post.payload))


def readable_posts(
    qs: QuerySet[FediRemoteActivity] | QuerySet[FediRemoteList],
    user: AbstractBaseUser | AnonymousUser | None,
) -> QuerySet[FediRemoteActivity] | QuerySet[FediRemoteList]:
    """Narrow ``qs``, peers' posts or the lists they carry, to the ones ``user`` may read.

    Narrow after :func:`newest_per_note`, or an edit that narrowed a post leaves the old version.
    """
    actor = actor_of(user)
    if suspended := suspended_servers():
        qs = qs.exclude(remote_actor__server__in=suspended)
    if suspended := blocked_accounts(SUSPEND):
        qs = qs.exclude(remote_actor_id__in=suspended)
    qs = without_removed(qs, "note_id" if qs.model is FediRemoteList else "object_id")
    readable = Q(audience=PUBLIC_AUDIENCE)
    if actor is None:
        return qs.filter(readable)
    followed = FediFollowing.objects.filter(actor=actor, state=FediFollowing.ACCEPTED).values(
        "remote_actor_id"
    )
    readable |= Q(audience=FOLLOWERS_AUDIENCE, remote_actor_id__in=followed) | Q(
        addressees__contains=f" {actor.actor_id} "
    )
    return qs.filter(readable).exclude(out_of_sight(actor, "remote_actor__id", muted_too=False))


def members_named(names: Iterable[str]) -> dict[str, AbstractBaseUser]:
    """Map each name to the member it names, whatever its case: the exact one, else the one only.

    Sign-ups refuse a name differing only by case; between older ones, nobody answers.
    """
    names = {name for name in names if isinstance(name, str) and name}
    members = get_user_model().objects
    named = {member.username: member for member in members.filter(username__in=names)}
    unmatched = names - named.keys()
    # Python and the database fold ASCII alike; anything else is folded by the database alone.
    plain = {name for name in unmatched if name.isascii()}
    found: dict[str, list] = {}
    if plain:
        uppers = {name.upper() for name in plain}
        for member in members.annotate(upper=Upper("username")).filter(upper__in=uppers):
            found.setdefault(member.upper, []).append(member)
    for name in unmatched:
        candidates = (
            found.get(name.upper(), [])
            if name in plain
            else list(members.filter(username__iexact=name)[:2])
        )
        if len(candidates) == 1:
            named[name] = candidates[0]
    return named
