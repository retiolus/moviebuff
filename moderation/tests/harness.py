"""Members, roles and staff for the moderation tests."""

from django.contrib.auth import get_user_model

from moderation.models import Capability, Role, StaffMember


def a_member(username: str, **extra):
    return get_user_model().objects.create_user(username, password="pass-for-tests", **extra)


def a_superuser(username: str = "root"):
    return get_user_model().objects.create_superuser(username, password="pass-for-tests")


def a_role(name: str, position: int, *permissions: str) -> Role:
    return Role.objects.create(name=name, position=position, permissions=sorted(permissions))


def staff(username: str, role: Role):
    member = a_member(username)
    StaffMember.objects.create(user=member, role=role)
    return member


def a_role_manager(username: str = "boss", position: int = 50):
    """A member who manages roles, ranked at ``position``."""
    return staff(username, a_role(f"Managers {position}", position, Capability.MANAGE_ROLES))
