"""Template tags for the pictures of accounts."""

from collections.abc import Container

from django import template

from moviebuff.avatars import stand_in_for

register = template.Library()


@register.simple_tag
def stand_in(handle: str, moviebuff_hosts: Container[str]) -> str:
    return stand_in_for(handle or "", moviebuff_hosts)
