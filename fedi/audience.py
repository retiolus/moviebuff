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
