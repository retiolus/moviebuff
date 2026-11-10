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

from collections.abc import Iterable

from django.db import models
from django.utils.translation import pgettext_lazy

# The public collection, as this server writes it.
AS_PUBLIC = "https://www.w3.org/ns/activitystreams#Public"

# The public collection, plus the compact forms older servers still write.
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


# Who a peer's post was written for, in Mastodon's three degrees. "Unlisted" is
# public here: whoever has the link may read it, and only the timelines are
# kept from it — see ``is_listed`` for those.
PUBLIC_AUDIENCE = "public"
FOLLOWERS_AUDIENCE = "followers"
DIRECT_AUDIENCE = "direct"
AUDIENCES = (PUBLIC_AUDIENCE, FOLLOWERS_AUDIENCE, DIRECT_AUDIENCE)
# Not an audience of a peer's post: who reads an unlisted one is everyone. How
# one is labelled beside the three, and the fourth degree a post of ours takes.
UNLISTED = "unlisted"


class Visibility(models.TextChoices):
    """Who may read a post of ours, or the entry it carries, in Mastodon's four degrees.

    Public is on every timeline; unlisted is public kept off them; followers is
    for the accounts that follow its author; direct is for the accounts it
    names — and an entry names nobody, so a direct one is its author's alone and
    never leaves this server.
    """

    PUBLIC = PUBLIC_AUDIENCE, pgettext_lazy("who may read a post", "Public")
    UNLISTED = UNLISTED, pgettext_lazy("who may read a post", "Unlisted")
    FOLLOWERS = FOLLOWERS_AUDIENCE, pgettext_lazy("who may read a post", "Followers only")
    DIRECT = DIRECT_AUDIENCE, pgettext_lazy("who may read a post", "Only me")


# The degrees anybody may read without being anyone in particular.
OPEN_VISIBILITIES = (Visibility.PUBLIC, Visibility.UNLISTED)


def visibility_field() -> models.CharField:
    """The column an entry keeps who may read it in.

    Public unless its author says otherwise: an entry held before there was a choice
    was published to everyone, and the database default says the same of it.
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


# From the widest to the narrowest: what an answer is capped by, and what is
# offered beneath a cap.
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

    ``named`` is who the post names — the person an answer answers — and each of
    them is addressed whatever the degree: a direct post is for them alone, and
    one for followers still reaches somebody it speaks to. A direct post naming
    nobody is addressed to nobody, and so goes nowhere.
    """
    named = [address for address in dict.fromkeys(named) if address]
    if visibility == Visibility.PUBLIC:
        return {"to": [AS_PUBLIC], "cc": [followers_url, *named]}
    if visibility == Visibility.UNLISTED:
        return {"to": [followers_url], "cc": [AS_PUBLIC, *named]}
    if visibility == Visibility.FOLLOWERS:
        return {"to": [followers_url], "cc": named}
    return {"to": named, "cc": []}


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


def delivered_to(activity: object, recipient: str, held: Iterable[str] = ()) -> object:
    """Name ``recipient`` on a post that reached its own inbox naming nobody.

    The sender strips ``bto`` and ``bcc`` before delivering (ActivityPub §6), so
    a post sent blind arrives addressed to no one; one that arrived so at a
    member's own inbox was for that member. It is written back as the ``bto``
    it was stripped of, beside ``held`` — whoever an earlier copy was delivered
    to — and so reads as direct to them and to nobody else. A blind post sent
    to the shared inbox names nobody the routing could hand it to, and is lost
    rather than shown.

    A post naming nobody that was *fetched* is the business of ``as_fetched``.
    """
    if not isinstance(activity, dict) or not recipient or addressed(activity):
        return activity
    return {**activity, "bto": sorted({*held, recipient})}


def as_fetched(document: object, signer: str | None) -> object:
    """Name ``signer`` on a post it fetched that names nobody.

    A server answers a signed request with what it lets the signer read, so a
    post handed over naming nobody was handed to them: it is written back as
    the ``bto`` it would have carried, the way a post delivered blind is, and
    reads as theirs alone. Fetched unsigned it is left as it is, since what a
    server shows anybody is public. Only a post or an activity — something
    somebody wrote or did — is a thing addressed at all.
    """
    if not signer or not isinstance(document, dict) or addressed(document):
        return document
    if not (document.get("attributedTo") or document.get("actor")):
        return document
    return {**document, "bto": [signer]}


def audience_of(payload) -> str:
    """Say who a peer's post was written for.

    Public when the public collection is named anywhere; for the author's
    followers when a followers collection is — every server that has one serves
    it under ``…/followers``; direct when it names accounts and nothing else.

    A post naming nobody at all is public: one delivered blind, or fetched by
    a signed request, has its reader written back first (see ``delivered_to``
    and ``as_fetched``), so one naming nobody even so was read off its author's
    server by asking without a signature — which is to say, as anyone may.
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


# How a post naming nobody is labelled: a direct entry is its author's alone.
ONLY_ME = "only_me"


def shown_as(visibility: str, note: dict | None, *, ours: bool) -> str:
    """Say who may read a post in the words its card is labelled with.

    One of ours that names nobody but its author is its author's alone. A peer's
    naming nobody was delivered to its reader blind: a message, not a note to self.
    """
    note = note or {}
    named = addressed({"object": note}) - _addresses(note.get("attributedTo"))
    if ours and visibility == Visibility.DIRECT and not named:
        return ONLY_ME
    return (visibility or "").lower()
