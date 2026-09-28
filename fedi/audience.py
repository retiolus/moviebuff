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


def audience_of(payload) -> str:
    """Say who a peer's post was written for.

    Public when the public collection is named anywhere; for the author's
    followers when a followers collection is — every server that has one serves
    it under ``…/followers``; direct when it names accounts and nothing else.

    A post naming nobody at all is public: nothing addressed to no one is ever
    delivered, so it can only have been read off the author's server by asking
    without a signature — which is to say, as anyone may.
    """
    to_whom = addressed(payload)
    if not to_whom or to_whom & PUBLIC:
        return PUBLIC_AUDIENCE
    if any(address.rstrip("/").endswith("/followers") for address in to_whom):
        return FOLLOWERS_AUDIENCE
    return DIRECT_AUDIENCE
