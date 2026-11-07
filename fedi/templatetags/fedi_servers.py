"""What a page says of the server an account or a post is on."""

from django import template

from fedi.services.domains import LIMIT, kept_away

register = template.Library()


@register.filter
def limited_by_moderators(address: str) -> bool:
    """Whether the server at ``address`` is limited, by its own block or a domain's above it."""
    return bool(address) and kept_away(address) == LIMIT
