"""Who may read a member's entries: author always, anyone if open, followers if for followers.

A direct entry is its author's alone.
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

FOR_A_FOLLOWER = (*OPEN_VISIBILITIES, Visibility.FOLLOWERS)


def sayable_in(visibility: str) -> tuple[str, ...]:
    """Return the visibilities of the entries a note addressed ``visibility`` may speak of."""
    if visibility in OPEN_VISIBILITIES:
        return OPEN_VISIBILITIES
    if visibility == Visibility.FOLLOWERS:
        return FOR_A_FOLLOWER
    return WIDEST_FIRST


def default_for(user: AbstractBaseUser) -> str:
    profile = getattr(user, "userprofile", None)
    chosen = getattr(profile, "default_visibility", "")
    return chosen if chosen in Visibility.values else Visibility.PUBLIC


def follows(viewer: AbstractBaseUser | AnonymousUser | None, owner: AbstractBaseUser) -> bool:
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
    if viewer is not None and viewer.is_authenticated and viewer.pk == owner.pk:
        return None
    return FOR_A_FOLLOWER if follows(viewer, owner) else OPEN_VISIBILITIES


def narrowed(rows: QuerySet, visible: tuple[str, ...] | None) -> QuerySet:
    return rows if visible is None else rows.filter(visibility__in=visible)


def readable(viewer: AbstractBaseUser | AnonymousUser | None, *, owner: str = "user") -> Q:
    """What a queryset of many members' entries keeps for ``viewer``: :func:`visible_to` in SQL."""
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

    A block between viewer and author hides it all; a suspended author is read by nobody else.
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

    Asked of the signing account, never its server: one follower there is not everybody there.
    """
    if visibility in OPEN_VISIBILITIES:
        return True
    if not signer:
        return False
    if visibility == Visibility.FOLLOWERS and follows_from_afar(signer, actor):
        return True
    return any(same_actor(signer, name) for name in named)


def follows_from_afar(signer: str, actor: FediActor) -> bool:
    return actor.followers.filter(
        remote_actor_id__in=actor_spellings(signer), state=FediFollower.ACCEPTED
    ).exists()


def visibility_form_field() -> forms.ChoiceField:
    """The visibility choice every entry form offers; optional, so an older page changes nothing."""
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
    if chosen:
        return chosen
    return entry.visibility if entry.pk else default_for(getattr(entry, "user", None))


class WatchAgainForm(ViewingDateForm):
    visibility = visibility_form_field()
