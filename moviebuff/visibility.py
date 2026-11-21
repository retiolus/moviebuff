"""Who may read a member's entries: what they choose, and who that lets in.

An entry carries one of the four degrees of :class:`fedi.audience.Visibility`.
Where a member says which — a form — that is what it is; everywhere else — one
tap, an import, what a media server reports — it is the default they set for
their account.

Read back, an entry is the member's own to see whatever it says; anyone's when it
is public or unlisted; and also the business of the accounts that follow its
author when it is for followers. A direct entry names nobody, so it is its
author's alone. The pages of one member ask :func:`visible_to`; the pages that
gather many members' entries — a title, a feed — filter with :func:`readable`.
"""

from __future__ import annotations

from collections.abc import Iterable

from django import forms
from django.contrib.auth.base_user import AbstractBaseUser
from django.contrib.auth.models import AnonymousUser
from django.db import models
from django.db.models import Exists, OuterRef, Q, QuerySet
from django.utils.translation import gettext_lazy as _
from django.utils.translation import pgettext_lazy

from fedi.audience import OPEN_VISIBILITIES, WIDEST_FIRST, Visibility, addressed
from fedi.models import FediActivity, FediActor, FediFollower, FediFollowing
from fedi.services.blocks import kept_apart
from fedi.services.domains import is_suspended
from fedi.utils import actor_spellings, same_actor
from fedi.utils_actor import actor_of
from moviebuff.viewing_dates import ViewingDateForm

# What a follower reads of the accounts they follow.
FOR_A_FOLLOWER = (*OPEN_VISIBILITIES, Visibility.FOLLOWERS)


def sayable_in(visibility: str) -> tuple[str, ...]:
    """Return the visibilities of the entries a note addressed ``visibility`` may speak of.

    Whoever a note reaches must already be able to read whatever it says: a
    public note may tell what anyone may read, one for followers what they may,
    and one kept to its author anything at all.
    """
    if visibility in OPEN_VISIBILITIES:
        return OPEN_VISIBILITIES
    if visibility == Visibility.FOLLOWERS:
        return FOR_A_FOLLOWER
    return WIDEST_FIRST


def default_for(user: AbstractBaseUser) -> str:
    """Return the visibility ``user`` gives an entry they said nothing about."""
    profile = getattr(user, "userprofile", None)
    chosen = getattr(profile, "default_visibility", "")
    return chosen if chosen in Visibility.values else Visibility.PUBLIC


def follows(viewer: AbstractBaseUser | AnonymousUser | None, owner: AbstractBaseUser) -> bool:
    """Whether ``viewer`` follows ``owner`` and was accepted."""
    actor = actor_of(viewer)
    owner_actor = getattr(owner, "fediactor", None)
    if actor is None or owner_actor is None:
        return False
    return FediFollowing.objects.filter(
        actor=actor, remote_actor_id=owner_actor.actor_id, state=FediFollowing.ACCEPTED
    ).exists()


def visible_to(
    viewer: AbstractBaseUser | AnonymousUser | None, owner: AbstractBaseUser
) -> tuple[str, ...] | None:
    """Return the visibilities ``viewer`` may read of ``owner``'s entries, ``None`` for all."""
    if viewer is not None and viewer.is_authenticated and viewer.pk == owner.pk:
        return None
    return FOR_A_FOLLOWER if follows(viewer, owner) else OPEN_VISIBILITIES


def narrowed(rows: QuerySet, visible: tuple[str, ...] | None) -> QuerySet:
    """Keep the rows of ``rows`` whose visibility is among ``visible`` (all for ``None``)."""
    return rows if visible is None else rows.filter(visibility__in=visible)


def readable(viewer: AbstractBaseUser | AnonymousUser | None, *, owner: str = "user") -> Q:
    """What a queryset of many members' entries keeps for ``viewer`` — :func:`visible_to` in SQL.

    ``owner`` is the path from the row to the member it belongs to.
    """
    seen = Q(visibility__in=OPEN_VISIBILITIES)
    if viewer is None or not viewer.is_authenticated:
        return seen
    seen |= Q(**{owner: viewer})
    actor = getattr(viewer, "fediactor", None)
    if actor is not None:
        followed = FediFollowing.objects.filter(
            actor=actor,
            remote_actor_id=OuterRef(f"{owner}__fediactor__actor_id"),
            state=FediFollowing.ACCEPTED,
        )
        seen |= Q(Exists(followed), visibility=Visibility.FOLLOWERS)
    return seen


def may_read_ours(viewer: AbstractBaseUser | AnonymousUser | None, activity: FediActivity) -> bool:
    """Whether ``viewer`` may read a post of this server's, stored as ``activity``.

    The rule of :func:`visible_to`, plus the accounts a post names: an answer
    for the accounts it speaks to is theirs to read as well as its author's. A
    member a block stands between them and its author reads none of it, open
    or not, as with a peer's (:func:`fedi.selectors.may_read_post`); nor does
    anybody but its author, while the moderators suspend them.
    """
    owner = getattr(activity.actor, "user", None)
    signed_in = viewer is not None and viewer.is_authenticated
    if signed_in and owner is not None and viewer.pk == owner.pk:
        return True
    if is_suspended(activity.actor.actor_id):
        return False
    if signed_in and kept_apart(actor_of(viewer), activity.actor.actor_id):
        return False
    if activity.visibility in OPEN_VISIBILITIES:
        return True
    if not signed_in or owner is None:
        return False
    if activity.visibility == Visibility.FOLLOWERS and follows(viewer, owner):
        return True
    actor = getattr(viewer, "fediactor", None)
    return actor is not None and actor.actor_id in addressed(activity.payload)


def may_fetch_ours(
    signer: str | None, *, actor: FediActor, visibility: str, named: Iterable[str] = ()
) -> bool:
    """Whether the account that signed a request from another server may read something of ours.

    The same degrees, asked of an account elsewhere: anyone for what is open, an
    accepted follower of ``actor`` for what is for followers, and whoever is
    ``named`` for what names them. Asked of the account that signed and never of
    its server: a server signing as itself follows nobody, and one follower there
    is not everybody there.
    """
    if visibility in OPEN_VISIBILITIES:
        return True
    if not signer:
        return False
    if visibility == Visibility.FOLLOWERS and follows_from_afar(signer, actor):
        return True
    return any(same_actor(signer, name) for name in named)


def follows_from_afar(signer: str, actor: FediActor) -> bool:
    """Whether the account at ``signer`` is an accepted follower of our ``actor``."""
    return actor.followers.filter(
        remote_actor_id__in=actor_spellings(signer), state=FediFollower.ACCEPTED
    ).exists()


def visibility_form_field() -> forms.ChoiceField:
    """The choice a form that writes an entry offers, the same on every one of them.

    Not required: a form that does not send it — an older page still open, a
    client of our own — leaves an entry as it was, and gives a new one the
    member's default (see :func:`kept_or_default`).
    """
    return forms.ChoiceField(
        label=pgettext_lazy("who may read a post", "Who can see it"),
        choices=Visibility.choices,
        required=False,
        help_text=_(
            "Only me keeps it on your own pages and sends it to no other server. "
            "Changing it later takes the post down and publishes it again."
        ),
        widget=forms.Select(attrs={"class": "form-select"}),
    )


def kept_or_default(chosen: str, entry: models.Model) -> str:
    """Return what a form said an entry's visibility is, or what it was, or the default."""
    if chosen:
        return chosen
    return entry.visibility if entry.pk else default_for(getattr(entry, "user", None))


class WatchAgainForm(ViewingDateForm):
    """A rewatch on another day: its date and who may read it, no grade."""

    visibility = visibility_form_field()
