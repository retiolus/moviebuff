"""Whether a page may offer a visitor to make an account here."""

from django import template

from users import invitations
from users.selectors_sign_ups import registration_mode

register = template.Library()


@register.simple_tag
def sign_ups_open() -> bool:
    """Whether anybody may ask for an account: open, or awaiting a moderator's yes."""
    return registration_mode() != "closed"


@register.filter
def via_token(member) -> str:
    """The token that names ``member`` on a sign-up link."""
    return invitations.via_token(member)
