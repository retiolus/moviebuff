"""The secret address a member's calendar app subscribes to."""

from __future__ import annotations

import secrets

from .models import UserProfile


def open_calendar_feed(*, profile: UserProfile) -> UserProfile:
    """Give ``profile`` a new calendar address; any previous one stops working at once."""
    profile.calendar_token = secrets.token_urlsafe(32)
    profile.save(update_fields=["calendar_token"])
    return profile


def close_calendar_feed(*, profile: UserProfile) -> UserProfile:
    profile.calendar_token = ""
    profile.save(update_fields=["calendar_token"])
    return profile
