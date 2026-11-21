"""The tags that put the notification scripts on a page, with what they need."""

from django import template
from django.conf import settings

from notifications.push import sound_url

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
        "member": getattr(user, "pk", ""),
        "csrf_token": context.get("csrf_token", ""),
    }


@register.inclusion_tag("notifications/live.html", takes_context=True)
def live_notifications(context):
    """Return what a signed-in page needs to ring from a background tab."""
    user = getattr(context.get("request"), "user", None)
    signed_in = getattr(user, "is_authenticated", False)
    profile = getattr(user, "userprofile", None) if signed_in else None
    return {
        "signed_in": profile is not None,
        "sound": sound_url(profile.notification_sound) if profile and profile.plays_sound else "",
        "csrf_token": context.get("csrf_token", ""),
    }
