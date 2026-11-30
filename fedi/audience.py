"""Whether a peer's post was meant for everyone's feeds.

Mastodon's "unlisted" names the public collection in ``cc``: only ``to`` lists a post.
"""

# Imports no model: the models read this module while they are being defined.

from __future__ import annotations

from collections.abc import Iterable

from django.db import models
from django.utils.translation import pgettext_lazy

AS_PUBLIC = "https://www.w3.org/ns/activitystreams#Public"

# The public collection, plus the compact forms older servers write.
PUBLIC = frozenset(
    {
        AS_PUBLIC,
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


# Who a peer's post was written for, in Mastodon's three degrees; "unlisted" is public here
# and only kept off timelines (``is_listed``).
PUBLIC_AUDIENCE = "public"
FOLLOWERS_AUDIENCE = "followers"
DIRECT_AUDIENCE = "direct"
AUDIENCES = (PUBLIC_AUDIENCE, FOLLOWERS_AUDIENCE, DIRECT_AUDIENCE)
UNLISTED = "unlisted"


class Visibility(models.TextChoices):
    """Who may read a post of ours, or the entry it carries, in Mastodon's four degrees.

    An entry names nobody, so a direct one is its author's alone and never leaves this server.
    """

    PUBLIC = PUBLIC_AUDIENCE, pgettext_lazy("who may read a post", "Public")
    UNLISTED = UNLISTED, pgettext_lazy("who may read a post", "Unlisted")
    FOLLOWERS = FOLLOWERS_AUDIENCE, pgettext_lazy("who may read a post", "Followers only")
    DIRECT = DIRECT_AUDIENCE, pgettext_lazy("who may read a post", "Only me")


OPEN_VISIBILITIES = (Visibility.PUBLIC, Visibility.UNLISTED)


def visibility_field() -> models.CharField:
    """The column an entry keeps who may read it in.

    Public by default.
    """
    return models.CharField(
        max_length=10,
        choices=Visibility.choices,
        default=Visibility.PUBLIC,
        db_default=Visibility.PUBLIC,
    )


def known_visibility(prefix: str) -> models.CheckConstraint:
    """The constraint that keeps an entry's visibility to the four degrees."""
    return models.CheckConstraint(
        condition=models.Q(visibility__in=Visibility.values), name=f"{prefix}_known_visibility"
    )


# From the widest to the narrowest: what an answer is capped by.
WIDEST_FIRST = (Visibility.PUBLIC, Visibility.UNLISTED, Visibility.FOLLOWERS, Visibility.DIRECT)


def narrower(first: str, second: str) -> str:
    """Return the narrower of two visibilities; an unknown one is taken for the narrowest."""
    rank = {value: n for n, value in enumerate(WIDEST_FIRST)}
    return max(first, second, key=lambda value: rank.get(value, len(WIDEST_FIRST)))


def widest(visibilities: Iterable[str]) -> str:
    """Return the widest of some visibilities, or the narrowest when there are none."""
    present = set(visibilities)
    return next((value for value in WIDEST_FIRST if value in present), Visibility.DIRECT)


def standing_for(visibility: str) -> str:
    """Return the visibility a stored row is addressed by, the narrowest for one not known."""
    return visibility if visibility in Visibility.values else Visibility.DIRECT


def up_to(widest: str) -> tuple[str, ...]:
    """Return the visibilities no wider than ``widest``, widest first."""
    if widest not in WIDEST_FIRST:
        return (Visibility.DIRECT,)
    return WIDEST_FIRST[WIDEST_FIRST.index(widest) :]


def addressed_as(visibility: str, followers_url: str, named: Iterable[str] = ()) -> dict:
    """Return the ``to`` and ``cc`` a post of ours is written with, the way Mastodon writes them.

    ``named`` is addressed whatever the degree; a direct post naming nobody goes nowhere.
    """
    named = [address for address in dict.fromkeys(named) if address]
    if visibility == Visibility.PUBLIC:
        return {"to": [AS_PUBLIC], "cc": [followers_url, *named]}
    if visibility == Visibility.UNLISTED:
        return {"to": [followers_url], "cc": [AS_PUBLIC, *named]}
    if visibility == Visibility.FOLLOWERS:
        return {"to": [followers_url], "cc": named}
    return {"to": named, "cc": []}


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

    Space-framed, so ``contains`` never matches a longer address starting with it.
    """
    named = sorted(addressed(payload) - PUBLIC)
    return f" {' '.join(named)} " if named else ""


def carrying_addressing(activity: object, obj: object) -> object:
    """Return ``obj`` addressed as the activity that carried it, if it names nobody itself.

    A bare Note inside a Create addressed to followers would pass for public read alone.
    """
    if not isinstance(obj, dict) or not isinstance(activity, dict) or addressed({"object": obj}):
        return obj
    carried = {name: activity[name] for name in ADDRESSING_FIELDS if activity.get(name)}
    return {**obj, **carried} if carried else obj


def delivered_to(activity: object, recipient: str, held: Iterable[str] = ()) -> object:
    """Name ``recipient`` on a post that reached its own inbox naming nobody.

    ``bto``/``bcc`` are stripped on delivery (ActivityPub §6): written back as ``bto``.
    """
    if not isinstance(activity, dict) or not recipient or addressed(activity):
        return activity
    return {**activity, "bto": sorted({*held, recipient})}


def as_fetched(document: object, signer: str | None) -> object:
    """Name ``signer`` on a post it fetched that names nobody.

    A signed fetch gets what the signer may read, so such a post is theirs alone.
    """
    if not signer or not isinstance(document, dict) or addressed(document):
        return document
    if not (document.get("attributedTo") or document.get("actor")):
        return document
    return {**document, "bto": [signer]}


def audience_of(payload) -> str:
    """Say who a peer's post was written for.

    Naming nobody is public: blind or signed reads had their reader written back first.
    """
    to_whom = addressed(payload)
    if not to_whom or to_whom & PUBLIC:
        return PUBLIC_AUDIENCE
    # A server with a followers collection serves it under ``…/followers``.
    if any(address.rstrip("/").endswith("/followers") for address in to_whom):
        return FOLLOWERS_AUDIENCE
    return DIRECT_AUDIENCE


def reach_of(audience: str, *, listed: bool) -> str:
    """Say who may read a peer's post in the words a post of ours is labelled with."""
    if audience == PUBLIC_AUDIENCE:
        return PUBLIC_AUDIENCE if listed else UNLISTED
    return audience


ONLY_ME = "only_me"


def shown_as(visibility: str, note: dict | None, *, ours: bool) -> str:
    """Say who may read a post in the words its card is labelled with.

    A peer's post naming nobody was delivered blind to its reader: a message, not a note to self.
    """
    note = note or {}
    named = addressed({"object": note}) - _addresses(note.get("attributedTo"))
    if ours and visibility == Visibility.DIRECT and not named:
        return ONLY_ME
    return (visibility or "").lower()
