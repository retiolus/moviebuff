"""Which of our members a peer's post is for, to read what it holds in their name.

A post for fewer than everyone is refused to a fetch the server signs for
nobody in particular: the servers that serve one serve it to the accounts it is
for, one account at a time. So what hangs from it — the answers under it, a
later copy of it — is asked for as one of those accounts, and always the same
one: the earliest of ours to follow its author, or the oldest of ours it names.
Only out of band, and only of the author's own server, so that no other server
learns who here reads what.
"""

from __future__ import annotations

from collections.abc import Iterable
from urllib.parse import urlparse

from fedi.audience import DIRECT_AUDIENCE, FOLLOWERS_AUDIENCE, PUBLIC_AUDIENCE
from fedi.models import FediActor, FediFollowing, FediReply
from fedi.utils import actor_spellings
from fedi.utils_remote import is_local_iri


def member_it_is_for(audience: str, author: str, addressees: str = "") -> FediActor | None:
    """Return the member a post for fewer than everyone is for, if one of ours is."""
    if audience == FOLLOWERS_AUDIENCE and author:
        following = (
            FediFollowing.objects.filter(
                remote_actor_id__in=actor_spellings(author), state=FediFollowing.ACCEPTED
            )
            .select_related("actor")
            .order_by("created_at", "pk")
            .first()
        )
        return following.actor if following is not None else None
    if audience == DIRECT_AUDIENCE:
        return FediActor.objects.filter(actor_id__in=addressees.split()).order_by("pk").first()
    return None


def asked_as(member: FediActor | None, author: str, url: str) -> FediActor | None:
    """Return ``member`` when ``url`` is on its author's own server, and ``None`` elsewhere."""
    return member if member is not None and _served_by_its_author(url, author) else None


def _served_by_its_author(url: str, author: str) -> bool:
    return bool(author) and urlparse(url).hostname == urlparse(author).hostname


def reading_again(reply: FediReply) -> tuple[bool, FediActor | None]:
    """Return whether an answer can be read again where it lives, and as which member.

    Ours lives here, so there is nobody to ask. A peer's public answer is read as
    anybody. One for fewer than everyone is read as a member it is for, when one
    of ours is and its author's own server serves it; otherwise not at all, since
    a refusal to a reader it is not for reads exactly like a deletion.
    """
    if is_local_iri(reply.ap_id):
        return False, None
    if reply.audience == PUBLIC_AUDIENCE:
        return True, None
    member = asked_as(
        member_it_is_for(reply.audience, reply.author_actor_id, reply.addressees),
        reply.author_actor_id,
        reply.ap_id,
    )
    return member is not None, member


def read_again(replies: Iterable[FediReply]) -> set[str]:
    """Return the addresses of those answers :func:`reading_again` would read again.

    For a page drawing a thread: the same rule, asked of every answer at once in
    two queries rather than one an answer.
    """
    held = [r for r in replies if not is_local_iri(r.ap_id)]
    again = {r.ap_id for r in held if r.audience == PUBLIC_AUDIENCE}
    closed = [
        r
        for r in held
        if r.audience != PUBLIC_AUDIENCE and _served_by_its_author(r.ap_id, r.author_actor_id)
    ]
    authors = {
        spelling
        for r in closed
        if r.audience == FOLLOWERS_AUDIENCE and r.author_actor_id
        for spelling in actor_spellings(r.author_actor_id)
    }
    followed = (
        {
            followed.rstrip("/")
            for followed in FediFollowing.objects.filter(
                remote_actor_id__in=authors, state=FediFollowing.ACCEPTED
            ).values_list("remote_actor_id", flat=True)
        }
        if authors
        else set()
    )
    named = {name for r in closed if r.audience == DIRECT_AUDIENCE for name in r.addressees.split()}
    ours = (
        set(FediActor.objects.filter(actor_id__in=named).values_list("actor_id", flat=True))
        if named
        else set()
    )
    for r in closed:
        if r.audience == FOLLOWERS_AUDIENCE and (r.author_actor_id or "").rstrip("/") in followed:
            again.add(r.ap_id)
        elif r.audience == DIRECT_AUDIENCE and ours.intersection(r.addressees.split()):
            again.add(r.ap_id)
    return again
