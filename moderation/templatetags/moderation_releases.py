"""The banner atop the administration while a newer release waits to be installed."""

from django import template

from ..selectors_releases import release_banner_for

register = template.Library()


@register.inclusion_tag("moderation/components/release_banner.html", takes_context=True)
def release_banner(context) -> dict:
    request = context.get("request")
    user = getattr(request, "user", None)
    return {"release": release_banner_for(user) if user is not None else None}
