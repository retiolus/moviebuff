"""The release calendar's iCalendar feed and its secret address."""

from __future__ import annotations

import hashlib

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.http import HttpResponse, HttpResponseNotFound
from django.shortcuts import redirect
from django.urls import reverse
from django.utils import timezone, translation
from django.utils.cache import get_conditional_response, patch_cache_control
from django.utils.http import url_has_allowed_host_and_scheme
from django.utils.translation import gettext as _
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

from fedi.utils import absolute_url
from moviebuff.calendar import entries, subscribed_reading
from moviebuff.calendar_choices import saved_choices
from moviebuff.calendar_ical import feed
from moviebuff.countries import reference_country
from moviebuff.logs import log_evt
from moviebuff.throttle import within_rolling_budget
from moviebuff.time_zones import counting_days_for

from .forms import CalendarFeedForm
from .models import HIDDEN_RESTRICTIONS, UserProfile, get_or_create_profile, language_of
from .services_calendar import close_calendar_feed, open_calendar_feed

FEED_BUDGET = 60
FEED_WINDOW = 3600
FEED_METHODS = "GET, HEAD, OPTIONS"


def feed_addresses(profile: UserProfile) -> dict | None:
    """The addresses a calendar app subscribes to, or ``None`` while there are none."""
    if not profile.calendar_token:
        return None
    https = absolute_url(reverse("calendar_feed", args=[profile.calendar_token]))
    rest = https.removeprefix("https://")
    # webcals: Thunderbird reads webcal as plain http and loses the answer redirected to https.
    return {"https": https, "webcal": "webcal://" + rest, "webcals": "webcals://" + rest}


# Nothing here acts for the member; calendar apps read CSRF's 403 to a PROPFIND as a wrong password.
@csrf_exempt
def calendar_feed(request, token):
    """The member's calendar as ``.ics``, from the database alone: apps poll it.

    The token is the whole access control; a dead one answers like an unknown one.
    """
    if request.method not in ("GET", "HEAD"):
        response = HttpResponse(status=200 if request.method == "OPTIONS" else 405)
        response["Allow"] = FEED_METHODS
        return _unlogged(response)
    profile = (
        UserProfile.objects.select_related("user")
        .filter(calendar_token=token)
        .exclude(calendar_token="")
        .first()
    )
    if profile is None or not profile.user.is_active or profile.restriction in HIDDEN_RESTRICTIONS:
        return _unlogged(HttpResponseNotFound())
    if not within_rolling_budget("calendar-feed", profile.pk, FEED_BUDGET, window=FEED_WINDOW):
        log_evt("calendar_feed.throttled", level="WARNING", user=profile.user_id)
        response = HttpResponse(status=429)
        response["Retry-After"] = str(FEED_WINDOW)
        return _unlogged(response)
    language = language_of(profile.user)
    with translation.override(language), counting_days_for(profile.user):
        found = entries(
            profile.user,
            how=subscribed_reading(timezone.localdate(), saved_choices(profile)),
            country=reference_country(profile, language),
            leave_out_hidden=True,
        )
        body = feed(found, stamped=timezone.now(), member=profile.user_id)
    etag = f'"{hashlib.sha256(body.encode()).hexdigest()[:32]}"'
    response = get_conditional_response(request, etag=etag) or HttpResponse(
        body, content_type="text/calendar; charset=utf-8"
    )
    response["ETag"] = etag
    # Otherwise LocaleMiddleware names the request's language, not the member's.
    response["Content-Language"] = language
    # The address is a secret: no shared cache, no index.
    patch_cache_control(response, private=True, no_transform=True)
    response["X-Robots-Tag"] = "noindex"
    response["Referrer-Policy"] = "no-referrer"
    return response


def _unlogged(response: HttpResponse) -> HttpResponse:
    """``response``, kept out of Django's request log, which would write the secret path."""
    response._has_been_logged = True
    return response


@login_required
@require_POST
def calendar_feed_manage(request):
    """Open, replace or turn off the member's calendar address."""
    form = CalendarFeedForm(request.POST)
    back = request.POST.get("next", "")
    if not url_has_allowed_host_and_scheme(
        back, allowed_hosts={request.get_host()}, require_https=request.is_secure()
    ):
        back = f"{reverse('settings')}?tab=account#calendar-feed"
    if not form.is_valid():
        messages.error(request, _("That did not work. Try again."))
        return redirect(back)
    profile = get_or_create_profile(request.user)
    if form.cleaned_data["action"] == CalendarFeedForm.OPEN:
        replaced = bool(profile.calendar_token)
        open_calendar_feed(profile=profile)
        if replaced:
            messages.success(request, _("Address changed."))
    else:
        close_calendar_feed(profile=profile)
        messages.success(request, _("Turned off."))
    return redirect(back)
