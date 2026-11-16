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
from django.contrib.auth.base_user import AbstractBaseUser
from django.contrib.auth.models import AnonymousUser
from django.db.models import Count, Exists, F, Max, Q, QuerySet, Window
from django.db.models.functions import RowNumber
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
from fedi.services.pieces import content_warning
from fedi.utils import absolute_url, normalize_ap_id, same_actor
from fedi.utils_actor import actor_of
from fedi.utils_remote import address_spellings, is_local_iri, peer_link, remote_profile_url
from moviebuff.visibility import may_read_ours, readable

# How long a pending request keeps refreshing itself before the page gives up
# and waits for the member to come back. An Accept normally lands in seconds;
# a locked account can sit pending for days and must not poll forever.
FOLLOW_SETTLE_SECONDS = 120

FOLLOW_LIST_PAGE_SIZE = 24

FOLLOWING = "following"
FOLLOWERS = "followers"
# Who asked to follow and is waiting for an answer: shown to the member asked.
REQUESTS = "requests"

# Distinguishes "nobody looked it up yet" from "looked it up, there is none".
_UNKNOWN = object()

# The two shapes a post of ours is addressed by: the note itself, and the
# activity that published it. Both are minted from a UUID (see ``fedi.urls``).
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

    An address is looked up under the spelling this server wrote, never under
    the one that was pasted: a note's identifier is minted from a UUID, and a
    UUID has one canonical spelling however it was copied.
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
    # An activity carrying no note of ours — a Like, a Follow — is not a post,
    # whatever else it names.
    return note if _OUR_NOTE.match(note) else None


def post_page_for(url: str, *, reader: AbstractBaseUser | AnonymousUser | None) -> str | None:
    """Return the page here that opens the post at ``url`` for ``reader``, if there is one.

    A post has an address wherever it was written, and pasting that address is
    how somebody asks to read it here. Ours answers at the address itself; a
    peer's answers at the page this server minted for it when the post arrived,
    with the origin one click from there.

    A peer's post is looked for by the identifier it carries and by the address
    it says a reader should open, because those differ on most servers and the
    one in a reader's clipboard is the second. Both are looked for under every
    spelling of what was pasted (see :func:`fedi.utils_remote.address_spellings`),
    so a link that came back from a browser's bar with a slash on the end, or
    from a share sheet with words added to it, still names the post it names.

    Nothing is dereferenced: a post this server never received has no page here,
    and dialling a stranger's server from a search box is not how it should get
    one. Nor does a post ``reader`` may not read, which is how its page answers
    them too: a search is not a way to learn what this server holds.
    """
    # Both pages this could name are served only where federation is on, so a
    # server with it off has no post to open rather than one that 404s.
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
        # Unindexed and asked last: what a note says to open is written inside
        # the payload, and only a post neither identifier matched needs it.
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

    Whoever may read the note is decided on that one, by the page that opens it
    and by every link that offers to: an author who narrowed a post narrowed it
    for both.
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

    An edit federates as a second activity carrying the same object
    (ActivityPub §6.3), so a feed that showed every activity would show the
    viewing once for the grade and once for the correction. Which of the two
    wins is settled here, and settled in SQL: what the page reads is the twenty
    rows it is going to draw, not every row the account ever posted so that
    Python can throw all but twenty of them away.

    The last one stored, not the latest ``published`` — that is what walking the
    rows newest-first and keeping the first of each note came to, and a peer is
    free to send us an edit before the post it edits.
    """
    known = qs.exclude(object_id="")
    # values() before annotate() is what makes this a GROUP BY; the trailing
    # values() is what makes it usable as the right-hand side of an IN.
    keep = known.order_by().values("object_id").annotate(newest=Max("id")).values("newest")
    return known.filter(id__in=keep)


def posts_held(
    note_ids: Iterable[str], *, reader: AbstractBaseUser | AnonymousUser | None
) -> dict[str, dict]:
    """Return what this server holds about each of those posts that ``reader`` may read.

    ``note`` is the post as its author wrote it, ``author`` how a card names
    them, ``href`` the page this server opens it on, ``by`` the peer who sent
    it, ``""`` for one of ours, and ``visibility`` who it is for, in the four
    degrees a card is labelled with. Read for a whole page
    of notes at once, and shared with whoever else needs to point at a post —
    an answer, for one, has no page of its own and is read at an anchor on the
    page of what it answers.

    Both tables, peers' first and ours second: a post of ours is one we are sure
    of, and a peer's row claiming the same address — which the host check on the
    way in already makes impossible — would not be allowed to stand for it.

    Oldest first in each, so that an edit stored beside the post it supersedes
    is the one left in the mapping.

    A peer's post ``reader`` may not read — a user, or ``None`` for nobody in
    particular — is left out as though it were not held: whatever points at it
    then says no more than what points at it already said.
    """
    note_ids = {note_id for note_id in note_ids if note_id}
    if not note_ids:
        return {}

    held: dict[str, dict] = {}
    peers = FediRemoteActivity.objects.filter(object_id__in=note_ids, type__in=["Create", "Update"])
    for row in (
        readable_posts(newest_per_note(peers), reader)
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
            # A peer's post is read on the page this server minted for it.
            "href": reverse("remote_note", args=[row["id"]]),
            "by": row["remote_actor__id"],
            "visibility": reach_of(row["audience"], listed=row["listed"]),
        }
    ours = FediActivity.objects.filter(
        readable(reader, owner="actor__user"),
        object_id__in=note_ids,
        type__in=["Create", "Update"],
        deleted_at__isnull=True,
    )
    if (actor := actor_of(reader)) is not None:
        ours = ours.exclude(out_of_sight(actor, "actor__actor_id", muted_too=False))
    # Nobody reaches a suspended member, whatever of theirs a peer's post points at.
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
            # A post of ours is at home under its own address.
            "href": row["object_id"],
            "by": "",
            "visibility": row["visibility"],
        }
    return held


def panel_id_for(target_actor_id: str) -> str:
    """Return the DOM id of the button that acts on ``target_actor_id``.

    A page may carry one button per account, and HTMX swaps whatever the id
    selects: sharing a single id would redraw the first row whichever one the
    reader clicked. Deriving it from the target also keeps the id stable across
    the reply to the POST, which is rendered by a different view.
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

    Wherever a page lists accounts — who follows whom, a search for people,
    the notifications — this is what turns the two strings a row carries into
    the three addresses the button posts to.

    ``None`` when there is nobody to offer it to, or when the handle says
    nothing this server can address.
    """
    if viewer is None or not getattr(viewer, "is_authenticated", False) or not actor_id:
        return None
    # "@name" for one of ours, "@name@host" for a peer's. The handle is what a
    # row stores; the id is what says which of the two it is.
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
        # A list of them would otherwise be a list of polls.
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


# What each reason a request is stuck comes to, said to the person who sent it.
# A reader wants to know whose side the trouble is on and whether to wait, not
# which address answered what — so nothing here names a host or a status code,
# and none of it says "error".
FOLLOW_TROUBLE = {
    FediFollowing.NO_SUCH_ACCOUNT: _("Their server says it has no account by that name."),
    FediFollowing.SERVER_SILENT: _("Their server has not answered."),
    FediFollowing.SERVER_REFUSED: _("Their server would not take the request."),
    FediFollowing.DELIVERY_STOPPED: _(
        "This server's moderators have stopped deliveries to theirs for now."
    ),
}


def follow_trouble(last_error: str) -> dict:
    """Say what is wrong with a stuck request, and whether it is still running.

    Anything not in the vocabulary is nothing to show. Rows written before there
    was one hold the text of an exception, which is precisely what a reader is
    not being handed any more.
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

    ``live`` is turned off where a page shows many buttons at once: one poll
    per pending row would multiply a page into a burst of requests. ``relation``
    lets such a page hand over the row it already read, so the buttons cost one
    query between them rather than one each; ``approves``, whether the account
    answers each follow itself, likewise.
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
        # Asked of an account only where the button says something about it:
        # following it, there is nothing left to ask.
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

    Nothing to offer to a visitor, nor to a member on their own page.
    ``blocked_by`` is whether that account blocked the viewer, here or from its
    own server; ``apart``, whether a block stands either way, which is what
    empties the page.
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
    """Say, for each of those accounts, whether it answers each follow itself.

    Two queries whatever the count — this server's members, and everyone else's —
    for a page that draws a follow button per account.
    """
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

    The requests are counted only with ``include_pending``: they are the
    member's own business, like the requests they sent.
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

    A follow is kept through the weeks before a suspended account goes, and no
    page names the account meanwhile, the member's own included: there is
    nothing of it left to open.
    """
    suspended = blocked_accounts(SUSPEND)
    return (
        actor.following.exclude(remote_actor_id__in=suspended),
        actor.followers.exclude(remote_actor_id__in=suspended),
    )


def follow_rows(actor, kind: str, *, include_pending: bool = False) -> list[dict]:
    """Describe the accounts on one side of ``actor``'s relationships.

    ``kind`` is :data:`FOLLOWING`, :data:`FOLLOWERS` or :data:`REQUESTS`. A
    request nobody has accepted yet is shown to the member who made it, or who
    was asked, and to no one else, which is also what the ActivityPub
    collections publish.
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
    # A follower row carries what the other server said about itself when it
    # subscribed, which is all we have for an account nobody here looked up.
    display_name = display_name or getattr(row, "display_name", "") or username
    avatar_url = avatar_url or getattr(row, "avatar_url", "")
    # An IRI with no name in it cannot be turned back into a follow URL, and
    # neither can a name no address can hold. Removing them needs neither.
    url = remote_profile_url(host, username) if username and host else ""
    return {
        "actor_id": actor_id,
        "is_local": False,
        "known": remote_actor is not None,
        "actionable": bool(url),
        "username": username,
        "host": host,
        # An account that never said its name, and that no name could be read
        # off, is known by its server alone: its address is a string of
        # digits nobody reads.
        "handle": f"@{username}@{host}" if username and host else host or actor_id,
        "display_name": display_name or (_("Unknown account") if host else actor_id),
        "url": url,
        "avatar_url": peer_link(avatar_url),
        "approves": bool(getattr(remote_actor, "approves_followers", False)),
    }


def _handle_of(actor_id: str) -> tuple[str, str]:
    """Return the handle an actor IRI implies, for an account never cached here.

    The host comes off the name as well as the front of it: Takahē, and so every
    NeoDB instance, writes an actor's address as ``/@alice@their.host/``, and the
    whole of that last segment read as a name gives ``alice@their.host``. No
    fediverse name may hold an ``@``, so what follows the first one is the host
    saying itself twice.

    A segment of digits alone is a number, not a name: Mastodon addresses its
    accounts ``/ap/users/117118364126089957`` too, and a page asked for that
    "name" is one WebFinger never finds.
    """
    parsed = urlparse(actor_id)
    username = parsed.path.rstrip("/").rsplit("/", 1)[-1].lstrip("@").split("@", 1)[0]
    return ("" if username.isdigit() else username), parsed.hostname or ""


# How many answers a card shows before it gives up and points at the thread.
# Two is what fits under a post without the post becoming the smaller half of
# what is drawn.
REPLY_PREVIEW = 2


# Who reads a page and who acts on it are one account, except for a member who
# turned federation off: they read as themselves and act as nobody (see
# fedi.views.acting_actor). What takes both says so with ``reader``.
AS_VIEWER = object()


def _reading(reader, viewer_actor):
    return viewer_actor if reader is AS_VIEWER else reader


def replies_under(
    note_ids, viewer_actor=None, limit: int = REPLY_PREVIEW, *, reader=AS_VIEWER
) -> dict:
    """Return the last few answers to each post on a page, oldest first.

    Read for the whole screenful at once, and cut to size in the database
    rather than in Python: a feed of twenty posts, one of which has four
    hundred answers, must not load four hundred rows to draw two of them.

    Picked newest first because the end of a conversation is the part worth
    showing, and handed back oldest first because that is the order a
    conversation is read in.

    An answer that is itself one of the posts on the page is left out of the
    thread under the post it answers. Both are drawn from the same screenful —
    a followed account's answer is a card of its own and a line under what it
    answers — and a reader met the same words twice, a few centimetres apart.
    The card is the one that stays, because it is why the page holds either.
    """
    ids = [note_id for note_id in dict.fromkeys(note_ids) if note_id]
    if not ids:
        return {}
    newest = Window(
        RowNumber(),
        partition_by=[F("parent_note_id")],
        order_by=[F("published").desc(), F("id").desc()],
    )
    rows = list(
        FediReply.objects.readable_by(_reading(reader, viewer_actor))
        .filter(parent_note_id__in=ids, deleted_at__isnull=True)
        .exclude(ap_id__in=ids)
        .annotate(rank=newest)
        .filter(rank__lte=limit)
        .order_by("parent_note_id", "published", "id")
    )
    strip_replies(rows, viewer_actor)
    under: dict = {}
    for reply in rows:
        under.setdefault(reply.parent_note_id, []).append(reply)
    return under


def reply_author(reply) -> dict:
    """How an answer names whoever wrote it: name, handle, avatar, and page.

    The same four fields a byline reads off a post, built the same way, because
    an answer is drawn by the same shape a post is and one of them saying
    "bob" while the other says "bob@peer.example" is two components, not one.

    The page is on this server, always. A peer's account has one — the one a
    byline already points at — and the address stored beside the answer is the
    one on *their* server, which is where the words came from and not where a
    reader of this site should be sent. An account this server has never heard
    of resolves to the same address: the page discovers it when it is opened,
    so one link serves the known and the unknown alike.

    One of ours is left as it is: what was stored for it is already a page here.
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
    # The last segment of the address, which is what every server minting an
    # actor id out of a username puts there.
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

    One query for a whole thread. Every answer needs it — an answer has no page
    of its own and is read at an anchor on the page of what it answers — and
    resolved one at a time it was a query per answer drawn.
    """
    wanted = {note_id for note_id in note_ids if note_id}
    if not wanted:
        return {}
    # A post of ours is at home under its own address, which is already a page.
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
    """Return how many live answers hang from each of those posts, that the viewer may read.

    One query for a whole page of them. A count per row is a query per row, and
    a film with a dozen entries from elsewhere draws a dozen rows.
    """
    wanted = {note_id for note_id in note_ids if note_id}
    if not wanted:
        return {}
    counted = (
        FediReply.objects.readable_by(viewer_actor)
        .filter(parent_note_id__in=wanted, deleted_at__isnull=True)
        .values("parent_note_id")
        .annotate(n=Count("id"))
    )
    return _tallied(counted, "parent_note_id")


# What a row shows for a post nobody has touched, and for a viewing that never
# published one at all — a row with no address to count anything under. Every
# key a strip reads is here, because a count the template cannot resolve is not
# a blank on the screen but a template error.
NO_STRIP = {**NO_REACTIONS, "note_id": "", "permalink": "", "replies": 0}


def strips_for(note_ids, viewer_actor=None, *, reader=AS_VIEWER) -> dict[str, dict]:
    """Return everything a row needs to draw a post's strip, by note id.

    The three readings a page of posts wants — what has been put on them, how
    many answers hang from them, and the page this server opens each on —
    gathered in three queries for the whole page rather than three per row.

    A list of reviews on a film's page is a list of posts and offers what a post
    offers, which is where this is wanted: the film page and a series' page draw
    the same strip the feed does, without building the whole card.
    """
    # Asked under whatever spelling the caller holds — a review row keeps the
    # id as the peer minted it, slash and all — and read under the one every
    # table is keyed on. Answered under the caller's, so the row finds its strip.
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

    An answer is a post and can be liked like one, so it needs the same tally
    the post above it carries. Counted here rather than by the template, which
    would ask once per answer drawn.

    Whose it is comes with it, because that is what decides whether it may be
    taken back — and it is read off the answer's own author rather than off
    anything the page sends back later. So does whether a moderator removed it,
    which a thread draws in its place instead of the answer.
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
        # An answer has no page of its own: it is read at an anchor on the page
        # of the post it hangs from, which is what its menu and its moment open
        # and what a card in a feed sends whoever wants to answer it.
        reply.permalink = f"{page}#reply-{reply.id}" if page else ""
        # Ours was published here, so there is no elsewhere to offer.
        reply.origin_url = "" if is_local_iri(reply.ap_id) else peer_link(reply.ap_id)
        # Where a preview is being drawn there is no thread to be a level of.
        # :func:`flatten_thread` says otherwise for the pages that have one.
        reply.level = 1
        reply.answers = ""
        reply.warning = content_warning(reply.raw)


# How deep a thread is drawn before it comes back to the margin. Past two, the
# column left for the words is narrower than the words, and an exchange nobody
# can read is not an exchange that was kept. What the shape stops saying, the
# answer says in a line of its own.
THREAD_INDENT_MAX = 2

# How many answers one page of a thread holds. A conversation this long is rare
# and a page of three hundred avatars is not; the walk that goes and gets a
# peer's thread is capped well under this already.
THREAD_PAGE_SIZE = 50


def flatten_thread(roots) -> list:
    """Return a thread as one list, depth first, each answer knowing its level.

    A tree in the database and a list on the page. Two levels are drawn as two
    columns and everything under them comes back to the second, carrying the
    name of whoever it answers so that nothing is lost by not indenting it.

    Depth first, so an answer is followed by what was said back to it rather
    than by the next answer to the post — which is the order the conversation
    happened in, and the only order in which a flattened level reads.
    """
    flat: list = []
    stack = [(reply, 1, "") for reply in reversed(list(roots))]
    while stack:
        reply, depth, answered = stack.pop()
        reply.level = min(depth, THREAD_INDENT_MAX)
        # Named only where the indent ran out: above that the shape says it.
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


def note_address(row) -> str:
    """Return the address of the note a shelf row published, or an empty string.

    A viewing of a film and a viewing of an episode both publish one and both
    keep its address, so the reading is here rather than once per app. Empty
    where the row published nothing — federation off, an import, or a row older
    than this server keeping the address — and a page with nothing to point at
    offers no way into a conversation rather than a dead link into one.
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

    An answer always names somebody, so the narrowest degree is the accounts it
    names rather than a note to oneself.
    """
    labels = {
        **dict(Visibility.choices),
        Visibility.DIRECT: pgettext_lazy("who may read a post", "Mentioned accounts only"),
    }
    return [(value, labels[value]) for value in up_to(cap)]


def _reach_of_posts(note_ids) -> dict[str, tuple[str, str]]:
    """Map each post, and the post its thread hangs from, to who it was written for.

    ``(visibility, root)`` per note, in three queries whatever the count — a post
    of ours, a peer's, and an answer held as nothing else — read the way
    :func:`fedi.services.reactions._holding` reads one.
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

    Reactions come from two directions — peers Like ours, and accounts here
    Like theirs — and a card shows one number for each kind, so both tables are
    counted and added. Read for the whole screenful at once: a count per card
    would be four queries a card, and a feed draws twenty of them.
    """
    ids = [note_id for note_id in dict.fromkeys(note_ids) if note_id]
    if not ids:
        return {}

    # An account that cannot post to the fediverse cannot like or boost anything
    # on it either, and is shown the numbers rather than controls that would refuse.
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

    # A post written for fewer than everyone takes no boost, and an answer to it
    # reaches no wider than it does: see fedi.services.reactions, whose rules
    # these are, read for a whole page.
    reach = _reach_of_posts(ids)
    for note_id in ids:
        own, root = reach.get(note_id, (Visibility.PUBLIC, ""))
        cap = narrower(own, reach[root][0]) if root in reach else own
        tally[note_id]["open_to_all"] = own in OPEN_VISIBILITIES
        tally[note_id]["reply_choices"] = reply_choices(cap)
        # An answer starts as wide as it may be, the way Mastodon's starts at
        # its parent's: the account's default is about its entries.
        tally[note_id]["reply_default"] = cap

    from_peers = (
        (FediLike, "likes"),
        (FediShare, "shares"),
    )
    # Nor a reaction of a suspended account: what it did is out of sight here.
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

    An answer is not a post and is not kept as one — see
    :func:`fedi.services.replies.keep_answer_in_thread` — so the query that
    reads a peer's posts cannot read it. It is shaped here into the same keys
    instead, the way :func:`shared_rows` shapes a boost, so that the loop
    drawing the cards need know nothing about which table a row came from.

    A page of an account is the whole of what this server knows they said, and
    their answers were the half of it with nowhere to appear: kept under the
    posts they answer, they were readable only by whoever thought to open the
    right one.
    """
    held = FediReply.objects.readable_by(viewer_actor).filter(
        author_actor_id=actor_id, deleted_at__isnull=True
    )
    if about_titles:
        held = held.filter(under_a_post_about_a_title())
    answers = list(held.order_by("-published", "-id")[:limit])
    if not answers:
        return []
    pages = posts_held(
        {reply.parent_note_id for reply in answers}, reader=getattr(viewer_actor, "user", None)
    )
    return [
        {
            # The note as its author wrote it, wrapped in the activity that
            # would have carried it, because that is the shape a card is read
            # from either way.
            "payload": {"type": "Create", "object": reply.raw or {}},
            "at": reply.published,
            "audience": reply.audience,
            "listed": is_listed({"object": reply.raw or {}}),
            # An answer has no page of its own here. It is read where it was
            # said: on the page of the post it hangs from, at the anchor its own
            # id makes.
            "local_url": _anchor_in(pages.get(reply.parent_note_id), reply.id),
        }
        for reply in answers
    ]


def under_a_post_about_a_title() -> Q:
    """Answers in a conversation that began from a post naming a film or a series.

    An answer is kept under the post its thread hangs from, and that post —
    ours or a peer's — already says whether it is about a title.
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
    following_ids: Iterable[str], limit: int, reader: AbstractBaseUser | AnonymousUser | None
) -> list[dict]:
    """Return the posts those accounts passed on, shaped like their own posts.

    A boost is a row in a table of its own — the post it carries belongs to
    whoever wrote it — so it cannot be read by the query that reads the rest of
    a feed. It is shaped here into the same keys instead, so that the merge
    below and the loop that draws the cards need know nothing about it beyond
    who passed it on.

    A post by an account the reader already follows is left out: it reaches
    them attributed to its author anyway, and a boost of it would be the same
    post twice on one screen.

    An answer passed on is a post passed on. It used to be dropped here for the
    reason the feeds dropped one — that half a conversation reads as nothing —
    and it now arrives carrying the line that says what it answers, so a card
    reads as an answer somebody thought worth sharing rather than as a stray
    remark. See :mod:`fedi.answers`.

    A boost carries the post as it was when it was passed on, and the post is
    drawn as it stands — its newest version, and only if ``reader`` may read
    that one: an author who narrowed a post since it was boosted is believed.
    Nor is a boost shown that either account is kept from ``reader`` by.
    """
    standing = readable_posts(
        newest_per_note(
            FediRemoteActivity.objects.filter(
                type__in=["Create", "Update"], payload__object__type="Note"
            )
        ),
        reader,
    )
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
            # When the boost reached us, not when the post was written: it is
            # the passing on that is new, and a feed is ordered by what is new.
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

    Everyone reads what was written for everyone. What was written for the
    author's followers is read here by a member who follows them — it reached
    this server for that member — and by nobody else. A post naming its readers
    one by one is not in either; see :func:`may_read_direct`. ``user`` may be
    ``None``: nobody in particular. None of it, to a member a block stands
    between them and the author, nor to anybody from a suspended server.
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

    What :func:`readable_posts` decides, for one post: written for everyone,
    for the followers of an account the reader follows, or naming the reader —
    whatever its audience, since a post names whoever it was delivered to. Never
    one a moderator removed.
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

    Held here is not readable by all: a post reaches this server for whoever
    follows its author or is named in it, and is stored once for all of them.
    A list is read by the rule the post carrying it is.
    Narrow after picking a note's standing post (:func:`newest_per_note`), not
    before — or an edit that narrowed a post leaves the version it replaced
    standing in its place. ``user`` may be ``None``: nobody in particular. None
    by an account a block stands between ``user`` and, nor from a suspended
    server or account, nor one a moderator removed, as :func:`may_read_post`.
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
