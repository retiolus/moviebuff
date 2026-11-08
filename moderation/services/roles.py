"""Making, changing and handing out roles, under Mastodon's rule of rank.

Whoever manages roles may touch only the ones ranked strictly below their own,
give a role only to somebody who stands below them, and grant only the
capabilities they hold themselves — on a role they make or change, and through
a role they hand out, take away or delete. Nobody changes their own role, and no
role reaches a superuser: those stand above every role and are made elsewhere.
"""

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.utils.translation import gettext as _

from ..access import capabilities_of, forget_standing, position_of
from ..models import LOWEST_POSITION, Capability, ModerationAction, Role, StaffMember
from .log import record
from .sign_ups import withdraw_invites_of_the_uninvited


class RoleRefused(Exception):
    """A change to roles this person may not make, said in words a page can show."""


class RoleGone(RoleRefused):
    """The role was deleted by somebody else between the page and the change."""


def _locked(role: Role) -> Role:
    try:
        return Role.objects.select_for_update().get(pk=role.pk)
    except Role.DoesNotExist as gone:
        raise RoleGone(_("That role no longer exists.")) from gone


def _may_manage_roles(by) -> None:
    if Capability.MANAGE_ROLES not in capabilities_of(by):
        raise RoleRefused(_("You may not manage roles."))


def _below(by, position: int) -> None:
    if position >= position_of(by):
        raise RoleRefused(_("That is not below your own role."))


def outranked_by(by, role: Role) -> bool:
    """Say whether ``by`` stands above ``role`` and may therefore change it."""
    return Capability.MANAGE_ROLES in capabilities_of(by) and role.position < position_of(by)


def may_make_roles(by) -> bool:
    """Say whether there is any rank left below ``by`` for a role they make."""
    return Capability.MANAGE_ROLES in capabilities_of(by) and position_of(by) > LOWEST_POSITION


def within_reach(by, role: Role) -> bool:
    """Say whether ``by`` may hand ``role`` out, take it away or delete it.

    Above it is not enough: a role carrying a capability ``by`` lacks would let
    them raise somebody past what they hold themselves.
    """
    return outranked_by(by, role) and role.capabilities() <= capabilities_of(by)


def _within(by, role: Role) -> None:
    _below(by, role.position)
    if not role.capabilities() <= capabilities_of(by):
        raise RoleRefused(_("That role grants permissions you don't hold."))


def _saved(role: Role) -> None:
    """Save ``role``, saying a name taken in the meantime the way validation says it."""
    try:
        with transaction.atomic():
            role.save()
    except IntegrityError as clash:
        raise ValidationError({"name": _("Another role already has that name.")}) from clash


def _granted(by, asked: set[str], kept: set[str]) -> list[str]:
    """Return the permissions a role ends up with when ``by`` asks for ``asked``.

    What ``by`` does not hold is theirs neither to give nor to take away, so it
    stays as the role had it, whatever the form sent.
    """
    held = capabilities_of(by)
    return sorted((asked & held) | (kept - held))


@transaction.atomic
def role_create(*, by, name: str, position: int, permissions: list[str]) -> Role:
    _may_manage_roles(by)
    _below(by, position)
    role = Role(name=name, position=position, permissions=_granted(by, set(permissions), set()))
    role.full_clean()
    _saved(role)
    record(
        by=by,
        kind=ModerationAction.Kind.ROLE_CREATED,
        target_label=role.name,
        target_ref=f"role:{role.pk}",
        data={"position": role.position, "permissions": role.permissions},
    )
    return role


@transaction.atomic
def role_update(*, by, role: Role, name: str, position: int, permissions: list[str]) -> Role:
    role = _locked(role)
    _may_manage_roles(by)
    _below(by, role.position)
    _below(by, position)
    before = {"name": role.name, "position": role.position, "permissions": role.permissions}
    role.name = name
    role.position = position
    role.permissions = _granted(by, set(permissions), set(role.permissions))
    role.full_clean()
    _saved(role)
    after = {"name": role.name, "position": role.position, "permissions": role.permissions}
    changes = {key: [before[key], after[key]] for key in before if before[key] != after[key]}
    if changes:
        record(
            by=by,
            kind=ModerationAction.Kind.ROLE_CHANGED,
            target_label=role.name,
            target_ref=f"role:{role.pk}",
            data=changes,
        )
    if "permissions" in changes:
        holders = [membership.user for membership in role.holders.select_related("user")]
        withdraw_invites_of_the_uninvited(by=by, users=holders)
    return role


@transaction.atomic
def role_delete(*, by, role: Role) -> int:
    """Delete ``role``; whoever held it is left without one. Returns how many did."""
    role = _locked(role)
    _may_manage_roles(by)
    _within(by, role)
    members = [membership.user for membership in role.holders.select_related("user")]
    holders = [member.get_username() for member in members]
    record(
        by=by,
        kind=ModerationAction.Kind.ROLE_DELETED,
        target_label=role.name,
        target_ref=f"role:{role.pk}",
        data={"holders": holders, "permissions": role.permissions},
    )
    role.delete()
    withdraw_invites_of_the_uninvited(by=by, users=members)
    return len(holders)


def _may_change_standing_of(by, user) -> StaffMember | None:
    """Refuse unless ``by`` may change ``user``'s role; return the one they hold.

    The account's own row is locked first, so two changes to one person's role
    run one after the other: the second reads the role the first gave, rather
    than finding none and writing over it. The lock is the kind that leaves the
    row's key alone, because the same row is what a log line written by that
    person points to, and checking such a pointer takes a key lock: a full lock
    here would deadlock two managers acting on each other at once.
    """
    _may_manage_roles(by)
    if user.pk == by.pk:
        raise RoleRefused(_("You may not change your own role."))
    get_user_model().objects.select_for_update(no_key=True).filter(pk=user.pk).first()
    if user.is_superuser:
        raise RoleRefused(_("A superuser stands above every role."))
    current = StaffMember.objects.select_related("role").filter(user=user).first()
    if current is not None and not within_reach(by, current.role):
        raise RoleRefused(
            _("@%(name)s holds the role %(role)s, which you may not change.")
            % {"name": user.get_username(), "role": current.role.name}
        )
    return current


@transaction.atomic
def role_grant(*, by, user, role: Role) -> StaffMember:
    """Give ``user`` the role ``role``, in place of any role they held."""
    if not user.is_active:
        raise RoleRefused(_("That account is deactivated."))
    current = _may_change_standing_of(by, user)
    role = _locked(role)
    _within(by, role)
    if current is not None and current.role_id == role.pk:
        return current
    previous = current.role.name if current is not None else ""
    membership, _created = StaffMember.objects.update_or_create(
        user=user, defaults={"role": role, "granted_by": by}
    )
    forget_standing(user)
    record(
        by=by,
        kind=ModerationAction.Kind.ROLE_GRANTED,
        target_label=user.get_username(),
        target_ref=f"user:{user.pk}",
        data={"role": role.name, "previous": previous},
    )
    withdraw_invites_of_the_uninvited(by=by, users=[user])
    return membership


@transaction.atomic
def role_revoke(*, by, user) -> bool:
    """Take ``user``'s role away. Returns whether they held one."""
    current = _may_change_standing_of(by, user)
    if current is None:
        return False
    name = current.role.name
    current.delete()
    forget_standing(user)
    record(
        by=by,
        kind=ModerationAction.Kind.ROLE_REVOKED,
        target_label=user.get_username(),
        target_ref=f"user:{user.pk}",
        data={"role": name},
    )
    withdraw_invites_of_the_uninvited(by=by, users=[user])
    return True
