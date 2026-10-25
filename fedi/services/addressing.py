"""Who a delivery to the shared inbox belongs to.

ActivityPub §7.1.3 hands the shared inbox one copy of an activity for the whole
server and leaves it to the receiver to work out which local accounts it is
for. Three questions answer that, and a delivery can be for the accounts any of
them names:

* who the activity **addresses** — a local account written in ``to`` or ``cc``;
* whose **audience** it addresses — the public collection, or the sender's own
  followers, which stand for every local account that follows them;
* what the activity is **about** — a Follow and the answers to one carry no
  addressing at all, a Like or an Announce names the note it is put on rather
  than the account that wrote it, and a Flag names an account and posts.

Nothing here dereferences a remote address: this runs inside a request cycle,
where a peer's collection URL is a name to read, never one to dial.
"""

import re
from urllib.parse import urlparse

from django.conf import settings
from django.db.models import Q

from fedi.audience import PUBLIC
from fedi.models import FediActivity, FediFollowing, FediReply
from fedi.utils import normalize_ap_id

# ``bto`` and ``bcc`` are stripped before delivery, but a peer that leaves them
# in is naming a recipient all the same.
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
    """Return the local accounts that follow ``actor_id``."""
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

    The public collection is one, and so is anything hanging off the sender's
    own actor URL — which is where every implementation puts their followers.
    Reading it that way costs no request, and a peer's followers collection is
    not something to fetch while a request is waiting on the answer.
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
        # An Accept or a Reject quotes the Follow *we* sent, and that Follow
        # names us as its actor; an Undo quotes what it undoes.
        return [url for url in (_id_of(obj.get("object")), _id_of(obj.get("actor"))) if url]
    url = _id_of(obj)
    return [url] if url else []


def recipients(activity: dict) -> set[str]:
    """Return the local accounts a shared-inbox delivery is for."""
    sender = _id_of(activity.get("actor"))
    addresses = addressed_in(activity)

    accounts = {name for url in addresses if (name := account_named(url))}
    if _speaks_to_the_senders_audience(addresses, sender):
        accounts |= followers_of(sender)
    for url in _subjects(activity):
        # A Follow names the account it asks for; a Like or an Announce names a
        # note, and it is that note's author the reaction belongs to.
        if name := (account_named(url) or author_of(url)):
            accounts.add(name)
    if activity.get("type") == "Flag":
        # A report of a peer's answer to one of ours, which Mastodon passes on
        # to the server the answer was written to (see fedi.services.reports).
        accounts |= _answered_here(_subjects(activity))
    return accounts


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
