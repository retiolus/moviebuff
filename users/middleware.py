"""What a member's profile decides for every request: language, zone, and how far they may act."""

from django.conf import settings
from django.contrib import messages
from django.db.models import Q
from django.http import HttpResponse, HttpResponseForbidden, HttpResponseRedirect
from django.urls import NoReverseMatch, Resolver404, resolve, reverse
from django.utils import timezone, translation
from django.utils.http import url_has_allowed_host_and_scheme
from django.utils.translation import gettext as _

from moviebuff.time_zones import COOKIE_NAME, is_usable, server_day, zone_named
from users.models import HIDDEN_RESTRICTIONS, Restriction, UserProfile
from users.selectors_restrictions import restriction_in_force

SAFE_METHODS = ("GET", "HEAD", "OPTIONS")

# What a held-back member can still do: leave, secure the account, read notices, export data,
# change settings that affect nobody else. The poll is here: refused, it would loop every 45 s.
STILL_ALLOWED = frozenset(
    {
        "logout",
        "data_export",
        "data_export_download",
        "password_change",
        "password_change_done",
        "two_factor_enrol",
        "two_factor_codes",
        "two_factor_off",
        "login_verify",
        "set_language",
        "set_feed_own_posts",
        "remember_device",
        "forget_device",
        "notification_count",
        "announcement_dismiss",
        "account_standing",
        "account_appeal",
        "service_worker",
        "manifest",
        "offline",
        "favicon",
    }
)

# A member who asked for their account to be erased can still call it off.
STILL_ALLOWED_LEAVING = frozenset({"account_leaving", "account_leaving_cancel"})

# A frozen member can still shut out and mute accounts: self-protection that
# publishes nothing but the Block itself. A suspended member cannot.
STILL_ALLOWED_FROZEN = frozenset(
    {"block_account", "unblock_account", "mute_account", "unmute_account"}
)


def profile_columns(request) -> tuple | None:
    """Return the signed-in member's language, restriction, its end, the last day they were seen
    and their chosen and browser zones, in one query per request.
    """
    if hasattr(request, "_profile_columns"):
        return request._profile_columns
    user = getattr(request, "user", None)
    row = None
    if user is not None and user.is_authenticated:
        # Columns, not the profile: this runs on every authenticated request.
        row = (
            UserProfile.objects.filter(user=user)
            .values_list(
                "language",
                "restriction",
                "restriction_ends_at",
                "last_seen_on",
                "time_zone",
                "browser_time_zone",
            )
            .first()
        )
    request._profile_columns = row
    return row


class UserLanguageMiddleware:
    """Let a member's stored language outrank the browser's Accept-Language.

    Runs after ``LocaleMiddleware``, so it replaces what the cookie and header chose.
    """

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        language = self.stored_language(request)
        if language:
            translation.activate(language)
            request.LANGUAGE_CODE = language
        return self.get_response(request)

    @staticmethod
    def stored_language(request):
        """Return the member's chosen language, or "" to leave the choice alone."""
        row = profile_columns(request)
        language = row[0] if row else ""
        if not language:
            return ""
        # A language dropped from settings.LANGUAGES leaves rows behind: it is not shipped.
        if language not in dict(settings.LANGUAGES):
            return ""
        return language


class MemberSeenMiddleware:
    """Note the day a signed-in member uses the site, once a day, for NodeInfo's active users."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        row = profile_columns(request)
        # NodeInfo counts active members by it.
        today = server_day()
        # A tab left in the background still asks for news, saying so: nobody is there.
        if row and row[3] != today and request.GET.get("away") != "1":
            UserProfile.objects.filter(user=request.user).filter(
                Q(last_seen_on__lt=today) | Q(last_seen_on__isnull=True)
            ).update(last_seen_on=today)
        return self.get_response(request)


class UserTimeZoneMiddleware:
    """Count a signed-in member's days in their zone, and anybody else's in the server's.

    A member who chose none follows the zone their browser leaves in a cookie.
    """

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        # Always set: a zone left active by the previous request on this thread would leak.
        with timezone.override(self.zone(request)):
            return self.get_response(request)

    @staticmethod
    def zone(request):
        row = profile_columns(request)
        if not row:
            return None
        chosen, seen = row[4], row[5]
        browser = request.COOKIES.get(COOKIE_NAME, "")
        # Kept fresh even under a chosen zone: Settings names it beside "Follow my browser".
        if browser != seen and is_usable(browser):
            UserProfile.objects.filter(user=request.user).update(browser_time_zone=browser)
            seen = browser
        return zone_named(chosen or seen)


class MemberRestrictionMiddleware:
    """Keep a frozen member from writing, and a hidden one from everything but their notice.

    After the message middleware, because a refusal says why; background work stands down itself.
    """

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        row = profile_columns(request)
        held = restriction_in_force(row[1], row[2]) if row else ""
        if held in (Restriction.FROZEN, *HIDDEN_RESTRICTIONS) and not self._exempt(request, held):
            if held in HIDDEN_RESTRICTIONS:
                return self._to_standing(request)
            if request.method not in SAFE_METHODS:
                return self._refuse_a_frozen_write(request)
        return self.get_response(request)

    @staticmethod
    def _exempt(request, held: str) -> bool:
        path = request.path_info
        if path.startswith(settings.STATIC_URL):
            return True
        allowed = STILL_ALLOWED
        if held == Restriction.FROZEN:
            allowed = allowed | STILL_ALLOWED_FROZEN
        elif held == Restriction.LEAVING:
            allowed = allowed | STILL_ALLOWED_LEAVING
        try:
            return resolve(path).url_name in allowed
        except Resolver404:
            return False

    @staticmethod
    def _standing_url() -> str:
        try:
            return reverse("account_standing")
        except NoReverseMatch:
            return ""

    def _to_standing(self, request):
        url = self._standing_url()
        if not url:
            return HttpResponseForbidden(_("Your account is suspended."))
        return self._go(request, url)

    def _refuse_a_frozen_write(self, request):
        message = _("Your account is frozen: you can read, but not post, react or follow.")
        messages.error(request, message)
        if request.headers.get("HX-Request"):
            # htmx swaps nothing on a 4xx, so the refusal is a redirect it follows.
            return self._go(request, self._standing_url() or reverse("home"))
        referer = request.headers.get("Referer", "")
        back = url_has_allowed_host_and_scheme(
            referer, allowed_hosts={request.get_host()}, require_https=request.is_secure()
        )
        return HttpResponseRedirect(referer if back else reverse("home"))

    @staticmethod
    def _go(request, url: str):
        if request.headers.get("HX-Request"):
            response = HttpResponse()
            response["HX-Redirect"] = url
            return response
        return HttpResponseRedirect(url)
