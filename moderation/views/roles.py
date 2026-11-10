"""Roles: the list of them, making and changing one, and who holds it.

A role ranked at or above the reader's own is shown and never offered for
change; asking to change it anyway is answered 403. One below them carrying a
permission they lack can be renamed and re-ranked, but neither handed out,
taken away nor deleted by them.
"""

from django.contrib import messages
from django.core.exceptions import PermissionDenied, ValidationError
from django.shortcuts import get_object_or_404, redirect, render
from django.utils.translation import gettext as _
from django.utils.translation import ngettext
from django.views.decorators.http import require_POST

from ..access import capabilities_of, staff_required
from ..forms import GrantForm, RoleForm, presets_for
from ..models import Capability, Role
from ..sections import sections_for
from ..selectors import holders_of, roles_with_holders, superusers
from ..services.roles import (
    RoleGone,
    RoleRefused,
    may_make_roles,
    outranked_by,
    role_create,
    role_delete,
    role_grant,
    role_revoke,
    role_update,
    within_reach,
)


@staff_required(Capability.MANAGE_ROLES)
def moderation_roles(request):
    roles = list(roles_with_holders())
    for role in roles:
        role.changeable = outranked_by(request.user, role)
    return render(
        request,
        "moderation/roles.html",
        {
            "sections": sections_for(request.user, "roles"),
            "roles": roles,
            "superusers": superusers(),
            "presets": presets_for(request.user),
            "may_create": may_make_roles(request.user),
        },
    )


def _attach(form, invalid: ValidationError) -> None:
    """Put a model's validation errors on the form, next to the fields they are about."""
    for field, problems in invalid.message_dict.items():
        form.add_error(field if field in form.fields else None, problems)


@staff_required(Capability.MANAGE_ROLES)
def moderation_role_new(request):
    if not may_make_roles(request.user):
        raise PermissionDenied
    if request.method == "POST":
        form = RoleForm(request.POST, by=request.user)
        if form.is_valid():
            try:
                role = role_create(by=request.user, **form.cleaned_data)
            except RoleRefused as refusal:
                form.add_error(None, str(refusal))
            except ValidationError as invalid:
                _attach(form, invalid)
            else:
                messages.success(request, _("Role %(name)s made.") % {"name": role.name})
                return redirect("moderation_role", role_id=role.pk)
    else:
        preset = presets_for(request.user).get(request.GET.get("preset", ""), {})
        form = RoleForm(initial=preset, by=request.user)
    return render(request, "moderation/role_form.html", {"form": form, "role": None})


def _changeable(request, role_id) -> Role:
    role = get_object_or_404(Role, pk=role_id)
    if not outranked_by(request.user, role):
        raise PermissionDenied
    return role


def _role_page(request, role: Role, *, form=None, grant_form=None, status: int = 200):
    held = capabilities_of(request.user)
    if form is None:
        form = RoleForm(
            initial={"name": role.name, "position": role.position, "permissions": role.permissions},
            by=request.user,
        )
    return render(
        request,
        "moderation/role_form.html",
        {
            "form": form,
            "role": role,
            "kept": [
                label
                for value, label in Capability.choices
                if value in role.permissions and value not in held
            ],
            "within_reach": within_reach(request.user, role),
            "holders": holders_of(role),
            "grant_form": grant_form or GrantForm(),
        },
        status=status,
    )


@staff_required(Capability.MANAGE_ROLES)
def moderation_role(request, role_id):
    role = _changeable(request, role_id)
    if request.method != "POST":
        return _role_page(request, role)
    form = RoleForm(request.POST, by=request.user)
    if form.is_valid():
        try:
            role = role_update(by=request.user, role=role, **form.cleaned_data)
        except RoleGone as gone:
            messages.error(request, str(gone))
            return redirect("moderation_roles")
        except RoleRefused as refusal:
            form.add_error(None, str(refusal))
        except ValidationError as invalid:
            _attach(form, invalid)
        else:
            messages.success(request, _("Role %(name)s saved.") % {"name": role.name})
            return redirect("moderation_role", role_id=role.pk)
    return _role_page(request, role, form=form, status=400)


@staff_required(Capability.MANAGE_ROLES)
def moderation_role_delete(request, role_id):
    role = _changeable(request, role_id)
    if not within_reach(request.user, role):
        raise PermissionDenied
    if request.method != "POST":
        return render(
            request, "moderation/role_delete.html", {"role": role, "holders": holders_of(role)}
        )
    try:
        count = role_delete(by=request.user, role=role)
    except RoleGone as gone:
        messages.error(request, str(gone))
        return redirect("moderation_roles")
    except RoleRefused as refusal:
        raise PermissionDenied(str(refusal)) from refusal
    if count:
        said = ngettext(
            "Role %(name)s deleted; %(count)d member no longer holds a role.",
            "Role %(name)s deleted; %(count)d members no longer hold a role.",
            count,
        )
    else:
        said = _("Role %(name)s deleted.")
    messages.success(request, said % {"name": role.name, "count": count})
    return redirect("moderation_roles")


@staff_required(Capability.MANAGE_ROLES)
@require_POST
def moderation_role_grant(request, role_id):
    role = _changeable(request, role_id)
    form = GrantForm(request.POST)
    if form.is_valid():
        member = form.cleaned_data["username"]
        try:
            role_grant(by=request.user, user=member, role=role)
        except RoleRefused as refusal:
            form.add_error("username", str(refusal))
        else:
            messages.success(
                request,
                _("@%(name)s now holds the role %(role)s.")
                % {"name": member.get_username(), "role": role.name},
            )
            return redirect("moderation_role", role_id=role.pk)
    return _role_page(request, role, grant_form=form, status=400)


@staff_required(Capability.MANAGE_ROLES)
@require_POST
def moderation_role_revoke(request, role_id, user_id):
    role = _changeable(request, role_id)
    membership = get_object_or_404(holders_of(role), user_id=user_id)
    try:
        role_revoke(by=request.user, user=membership.user)
    except RoleRefused as refusal:
        messages.error(request, str(refusal))
    else:
        messages.success(
            request,
            _("@%(name)s no longer holds the role %(role)s.")
            % {"name": membership.user.get_username(), "role": role.name},
        )
    return redirect("moderation_role", role_id=role.pk)
