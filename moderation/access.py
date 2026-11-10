"""Who may open the moderation pages, and what each of them may do there.

Somebody holding no capability is answered 404 on every page here, so the
addresses do not tell a member or a crawler that a moderation area exists. A
member of the staff missing the one capability a page needs is answered 403:
they know the area, and are told what they may not do.
"""

from functools import wraps

from django.core.exceptions import PermissionDenied
from django.http import Http404

from .models import HIGHEST_POSITION, Capability, StaffMember

# Above every role a form can make, so a superuser outranks all of them.
SUPERUSER_POSITION = HIGHEST_POSITION + 1

_CACHE = "_moderation_standing"


def _standing(user) -> tuple[frozenset[str], int]:
    """Return what ``user`` may do and how high they stand, read once per request."""
    if not getattr(user, "is_authenticated", False) or not user.is_active:
        return frozenset(), 0
    cached = getattr(user, _CACHE, None)
    if cached is not None:
        return cached
    if user.is_superuser:
        standing = frozenset(Capability.values), SUPERUSER_POSITION
    else:
        membership = StaffMember.objects.select_related("role").filter(user=user).first()
        if membership is None:
            standing = frozenset(), 0
        else:
            standing = membership.role.capabilities(), membership.role.position
    setattr(user, _CACHE, standing)
    return standing


def forget_standing(user) -> None:
    """Drop what was read of ``user``'s role, after it changed in this request."""
    if hasattr(user, _CACHE):
        delattr(user, _CACHE)


def capabilities_of(user) -> frozenset[str]:
    return _standing(user)[0]


def can(user, capability: str) -> bool:
    return capability in capabilities_of(user)


def position_of(user) -> int:
    """How high ``user`` stands: 0 without a role, above every role for a superuser."""
    return _standing(user)[1]


def staff_required(*capabilities: str):
    """Let a view through for whoever holds one of ``capabilities``; 404 or 403 for anyone else."""

    def decorate(view):
        @wraps(view)
        def guarded(request, *args, **kwargs):
            held = capabilities_of(request.user)
            if not held:
                raise Http404
            if not held.intersection(capabilities):
                raise PermissionDenied
            return view(request, *args, **kwargs)

        return guarded

    return decorate
