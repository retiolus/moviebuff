"""What a page says of the server an account or a post is on, or of the account itself."""

from django import template

from fedi.models import account_block_of
from fedi.services.domains import LIMIT, kept_away

register = template.Library()


@register.filter
def limited_by_moderators(address: str) -> bool:
    """Whether the account at ``address`` is limited: its own block, its server's or a domain's."""
    return bool(address) and kept_away(address) == LIMIT


@register.filter
def account_limited(address: str) -> bool:
    """Whether the account at ``address`` is limited by a block on it alone."""
    return bool(address) and account_block_of(address) == LIMIT
