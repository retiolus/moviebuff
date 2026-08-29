"""The one tag that puts the push script on a page, with what it needs."""

from django import template
from django.conf import settings

register = template.Library()


@register.inclusion_tag("notifications/push_script.html", takes_context=True)
def push_script(context):
    """Return whether to offer push at all, and the key a browser subscribes with.

    On every page and not only on the settings panel: a browser replaces a
    subscription on its own schedule and tells nobody, so the address has to be
    handed over again wherever the reader happens to be, or a device goes quiet
    and nothing ever notices.
    """
    request = context.get("request")
    user = getattr(request, "user", None)
    return {
        "offered": bool(settings.WEBPUSH_ENABLED and getattr(user, "is_authenticated", False)),
        "public_key": settings.WEBPUSH_PUBLIC_KEY,
        "csrf_token": context.get("csrf_token", ""),
    }
