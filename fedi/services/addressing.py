"""Who a delivery to the shared inbox belongs to (ActivityPub §7.1.3).

Nothing here dereferences a remote address: this runs inside a request cycle.
"""

import re
from urllib.parse import urlparse

from django.conf import settings
from django.db.models import Q

from fedi.audience import PUBLIC
from fedi.models import (
    NOTE_ID_MAX,
    FediActivity,
    FediActor,
    FediFollower,
    FediFollowing,
    FediInboxActivity,
    FediRemoteActivity,
    FediRemoteKey,
    FediRemoteList,
    FediRemoteReview,
    FediReply,
    note_spellings,
    server_of,
)
from fedi.utils import actor_spellings, address_in, normalize_ap_id, same_actor
from notifications.models import Notification
from tv.models import FediRemoteTvReview

# ``bto`` and ``bcc`` are stripped before delivery, but a peer that leaves them in is naming a
# recipient all the same.
ADDRESSING_FIELDS = ("to", "cc", "bto", "bcc", "audience")

ACCOUNT_PATH = re.compile(r"^/users/([^/]+)$")
OBJECT_PATH = re.compile(r"^/(?:notes|activities)/[0-9a-fA-F-]{36}$")


def _id_of(value):
    """Return the IRI a field holds, whether written bare or as an object."""
    if isinstance(value, dict):
        value = value.get("id")
    return value if isinstance(value, str) else None


def _local_path(url) -> str:
    """Return the path an address points at here, or "" if it points elsewhere."""
    if not isinstance(url, str):
        return ""
    parsed = urlparse(url)
    if parsed.netloc.lower() != urlparse(settings.ACTIVITYPUB_DOMAIN).netloc.lower():
        return ""
    return parsed.path.rstrip("/")


def account_named(url) -> str | None:
    """Return the local account an actor address names, if it names one."""
    match = ACCOUNT_PATH.match(_local_path(url))
    return match.group(1) if match else None


def author_of(url) -> str | None:
    """Return the local account that published the note or activity at ``url``."""
    if not OBJECT_PATH.match(_local_path(url)):
        return None
    published = (
        FediActivity.objects.filter(Q(ap_id=url) | Q(object_id=url))
        .select_related("actor__user")
        .first()
    )
    return published.actor.user.username if published else None


def followers_of(actor_id) -> set[str]:
    if not actor_id:
        return set()
    return set(
        FediFollowing.objects.filter(
            remote_actor_id=actor_id, state=FediFollowing.ACCEPTED
        ).values_list("actor__user__username", flat=True)
    )


def addressed_in(activity: dict) -> list[str]:
    """Return every address the activity writes, across all the fields for it."""
    addresses = []
    for field in ADDRESSING_FIELDS:
        value = activity.get(field, [])
        if isinstance(value, str):
            value = [value]
        elif not isinstance(value, list):
            continue
        addresses.extend(url for item in value if (url := _id_of(item)))
    return addresses


def _speaks_to_the_senders_audience(addresses: list[str], sender: str | None) -> bool:
    """Return True when the activity addresses a collection the sender owns.

    The public collection or anything under the sender's actor URL counts; none is fetched.
    """
    prefix = f"{sender.rstrip('/')}/" if sender else None
    return any(
        address in PUBLIC or (prefix and address.startswith(prefix)) for address in addresses
    )


def _subjects(activity: dict) -> list[str]:
    """Return the addresses an activity names as its subject rather than its audience."""
    obj = activity.get("object")
    if isinstance(obj, list):
        # A Flag names the account it reports and the posts it is about.
        return [url for item in obj if (url := _id_of(item))]
    if isinstance(obj, dict):
        # An Accept or a Reject quotes the Follow *we* sent, and that Follow names us as its
        # actor; an Undo quotes what it undoes.
        return [url for url in (_id_of(obj.get("object")), _id_of(obj.get("actor"))) if url]
    url = _id_of(obj)
    return [url] if url else []


def recipients(activity: dict) -> set[str]:
    sender = _id_of(activity.get("actor"))
    addresses = addressed_in(activity)

    accounts = {name for url in addresses if (name := account_named(url))}
    if _speaks_to_the_senders_audience(addresses, sender):
        accounts |= followers_of(sender)
    for url in _subjects(activity):
        # A Follow names the account it asks for; a Like or an Announce names a note, and it is
        # that note's author the reaction belongs to.
        if name := (account_named(url) or author_of(url)):
            accounts.add(name)
    if activity.get("type") == "Flag":
        # A report of a peer's answer to one of ours, which Mastodon passes on to the server
        # the answer was written to (see fedi.services.reports).
        accounts |= _answered_here(_subjects(activity))
    if not accounts and activity.get("type") == "Delete":
        # Mastodon addresses a Delete to the public alone: whoever holds a copy takes it down.
        holder = _holder_of(sender, _id_of(activity.get("object")))
        accounts |= {holder} if holder else set()
    return accounts


def _holder_of(sender: str | None, deleted: str | None) -> str | None:
    """Return one account here holding what ``sender`` deletes; taking it down runs once."""
    if not sender or not deleted:
        return None
    if same_actor(deleted, sender):
        # Only an account whose key is held can be verified once its server stops serving it.
        if not FediRemoteKey.objects.filter(owner__in=actor_spellings(sender)).exists():
            return None
        followed = FediFollower.objects.filter(remote_actor_id__in=actor_spellings(sender))
        return _first(followed.values_list("actor__user__username", flat=True)) or _anyone(sender)
    # As Mastodon: an account deletes only what its own server published.
    spellings = note_spellings(deleted)
    if not spellings or not server_of(sender) or server_of(deleted) != server_of(sender):
        return None
    address = address_in(deleted)[:NOTE_ID_MAX]
    for named in (_thread_owner(address, sender), _held_for(sender, deleted), _told(spellings)):
        if named:
            return named
    kept = (
        FediRemoteActivity.objects.filter(object_id=address),
        FediRemoteReview.objects.filter(ap_id__in=spellings),
        FediRemoteTvReview.objects.filter(ap_id__in=spellings),
        FediRemoteList.objects.filter(note_id=address),
    )
    return _anyone(sender) if any(rows.exists() for rows in kept) else None


def _first(names) -> str | None:
    return next(iter(names[:1]), None)


def _anyone(sender: str) -> str | None:
    """Return a member following ``sender``, else the first account here."""
    following = FediFollowing.objects.filter(remote_actor_id__in=actor_spellings(sender))
    return _first(following.values_list("actor__user__username", flat=True)) or _first(
        FediActor.objects.order_by("pk").values_list("user__username", flat=True)
    )


def _thread_owner(address: str, sender: str) -> str | None:
    if not FediReply.objects.filter(ap_id=address).exists():
        return None
    return next(iter(_answered_here([address])), None) or _anyone(sender)


def _held_for(sender: str, deleted: str) -> str | None:
    from fedi.services.spam import held_address

    held = FediInboxActivity.objects.filter(
        held_sender=held_address(sender),
        held_note_id=held_address(deleted),
        status__in=[FediInboxActivity.HELD, FediInboxActivity.RECEIVED],
    )
    return _first(held.values_list("actor__user__username", flat=True))


def _told(spellings: list[str]) -> str | None:
    told = Notification.objects.filter(object_id__in=spellings)
    return _first(told.values_list("recipient__username", flat=True))


def _answered_here(addresses: list[str]) -> set[str]:
    """Return the local accounts whose post or answer one of ``addresses`` answers."""
    answers = (
        FediReply.objects.filter(ap_id__in=[normalize_ap_id(url) for url in addresses])
        .answering_ours()
        .select_related("parent__actor__user", "parent_reply")
    )
    names = set()
    for answer in answers:
        if answer.parent_reply_id:
            name = account_named(answer.parent_reply.author_actor_id)
        else:
            name = answer.parent.actor.user.username
        if name:
            names.add(name)
    return names
