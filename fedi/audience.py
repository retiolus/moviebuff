"""Whether a peer's post was meant for everyone's feeds.

A post held here is not a post anyone may read: it reached this server because
somebody here follows whoever wrote it, and it can be addressed to that
account's followers alone. Mastodon also writes "unlisted" posts — public to
whoever has the link, kept off every public timeline — by naming the public
collection in ``cc`` instead of ``to``. Only a post with it in ``to`` is one its
author put on the timelines, and only such a post goes on a feed read by people
who do not follow its author.

Kept free of model imports: the models read it while they are being defined.
"""

from __future__ import annotations

# The public collection, plus the compact forms older servers still write.
PUBLIC = frozenset(
    {
        "https://www.w3.org/ns/activitystreams#Public",
        "as:Public",
        "Public",
    }
)


def _addresses(value) -> set[str]:
    if isinstance(value, (str, dict)):
        value = [value]
    if not isinstance(value, list):
        return set()
    found = set()
    for item in value:
        if isinstance(item, dict):
            item = item.get("id")
        if isinstance(item, str):
            found.add(item)
    return found


def is_listed(payload) -> bool:
    """Whether the activity or the note it carries puts the post on public timelines."""
    if not isinstance(payload, dict):
        return False
    addressed = _addresses(payload.get("to"))
    obj = payload.get("object")
    if isinstance(obj, dict):
        addressed |= _addresses(obj.get("to"))
    return bool(addressed & PUBLIC)


# Who a peer's post was written for, in Mastodon's three degrees. "Unlisted" is
# public here: whoever has the link may read it, and only the timelines are
# kept from it — see ``is_listed`` for those.
PUBLIC_AUDIENCE = "public"
FOLLOWERS_AUDIENCE = "followers"
DIRECT_AUDIENCE = "direct"
AUDIENCES = (PUBLIC_AUDIENCE, FOLLOWERS_AUDIENCE, DIRECT_AUDIENCE)
# Not an audience: who reads an unlisted post is everyone. Only how it is
# labelled, beside the three, and what a list says of itself.
UNLISTED = "unlisted"

# Every field an activity or its note may name a recipient in.
ADDRESSING_FIELDS = ("to", "cc", "bto", "bcc", "audience")


def addressed(payload) -> set[str]:
    """Return every address the activity and the note it carries are sent to."""
    if not isinstance(payload, dict):
        return set()
    found = set()
    obj = payload.get("object")
    for part in (payload, obj if isinstance(obj, dict) else {}):
        for name in ADDRESSING_FIELDS:
            found |= _addresses(part.get(name))
    return found


def addressees_of(payload: dict) -> str:
    """Return every address the post names, the public collection aside.

    Space-framed, so that one account is found by ``contains`` without matching
    a longer address that begins with it.
    """
    named = sorted(addressed(payload) - PUBLIC)
    return f" {' '.join(named)} " if named else ""


def carrying_addressing(activity: object, obj: object) -> object:
    """Return ``obj`` addressed as the activity that carried it, if it names nobody itself.

    ActivityPub §6.2 has a ``Create`` and its object carry the same recipients,
    and nothing makes a sender honour it: a Note can arrive bare inside a Create
    addressed to its author's followers alone. Whatever reads the Note on its
    own — a review, an answer — would then take it for public.
    """
    if not isinstance(obj, dict) or not isinstance(activity, dict) or addressed({"object": obj}):
        return obj
    carried = {name: activity[name] for name in ADDRESSING_FIELDS if activity.get(name)}
    return {**obj, **carried} if carried else obj


def delivered_to(activity, recipient: str, held=()):
    """Name ``recipient`` on a post that reached its own inbox naming nobody.

    The sender strips ``bto`` and ``bcc`` before delivering (ActivityPub §6), so
    a post sent blind arrives addressed to no one; one that arrived so at a
    member's own inbox was for that member. It is written back as the ``bto``
    it was stripped of, beside ``held`` — whoever an earlier copy was delivered
    to — and so reads as direct to them and to nobody else. A blind post sent
    to the shared inbox names nobody the routing could hand it to, and is lost
    rather than shown.

    A post naming nobody that was *fetched* is left as it is: a server answers
    a request it cannot tie to anyone with what is public — see ``audience_of``.
    """
    if not isinstance(activity, dict) or not recipient or addressed(activity):
        return activity
    return {**activity, "bto": sorted({*held, recipient})}


def audience_of(payload) -> str:
    """Say who a peer's post was written for.

    Public when the public collection is named anywhere; for the author's
    followers when a followers collection is — every server that has one serves
    it under ``…/followers``; direct when it names accounts and nothing else.

    A post naming nobody at all is public: a post delivered blind has its
    reader written back first (see ``delivered_to``), so one naming nobody was
    read off its author's server by asking without a signature — which is to
    say, as anyone may.
    """
    to_whom = addressed(payload)
    if not to_whom or to_whom & PUBLIC:
        return PUBLIC_AUDIENCE
    if any(address.rstrip("/").endswith("/followers") for address in to_whom):
        return FOLLOWERS_AUDIENCE
    return DIRECT_AUDIENCE


def reach_of(audience: str, *, listed: bool) -> str:
    """Say who may read a peer's post in the words a post of ours is labelled with.

    The four degrees a list takes, and that a card's byline draws: public,
    unlisted — public kept off the timelines — followers, and direct.
    """
    if audience == PUBLIC_AUDIENCE:
        return PUBLIC_AUDIENCE if listed else UNLISTED
    return audience
