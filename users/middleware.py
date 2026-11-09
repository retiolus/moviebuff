"""What a member's profile decides for every request: their language, and how far they may act."""

from django.conf import settings
from django.contrib import messages
from django.http import HttpResponse, HttpResponseForbidden, HttpResponseRedirect
from django.urls import NoReverseMatch, Resolver404, resolve, reverse
from django.utils import translation
from django.utils.http import url_has_allowed_host_and_scheme
from django.utils.translation import gettext as _

from users.models import HIDDEN_RESTRICTIONS, Restriction, UserProfile
from users.selectors_restrictions import restriction_in_force

SAFE_METHODS = ("GET", "HEAD", "OPTIONS")

# What a held-back member can still do: leave, secure the account, read what the
# moderators wrote them, take a copy of their data (it publishes nothing, and a
# suspended account is erased within the month), and the settings that change
# nothing for anyone else. The poll is here because every page carries it: refused,
# a suspended member's own standing page would be sent to itself every 45 seconds.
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


def profile_columns(request) -> tuple[str, str, object] | None:
    """Return the signed-in member's language, restriction and its end, in one query per request."""
    if hasattr(request, "_profile_columns"):
        return request._profile_columns
    user = getattr(request, "user", None)
    row = None
    if user is not None and user.is_authenticated:
        # Read the columns rather than the profile: this runs on every
        # authenticated request, and nothing else here needs the row.
        row = (
            UserProfile.objects.filter(user=user)
            .values_list("language", "restriction", "restriction_ends_at")
            .first()
        )
    request._profile_columns = row
    return row


class UserLanguageMiddleware:
    """Let a member's stored language outrank the browser's Accept-Language.

    Runs after ``LocaleMiddleware``, so what it finds already reflects the cookie
    and the header; a stored choice replaces that, and no stored choice leaves it
    alone.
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
        # A language dropped from settings.LANGUAGES leaves the rows that chose it
        # behind. Serving it anyway would mean serving a catalogue this server no
        # longer ships.
        if language not in dict(settings.LANGUAGES):
            return ""
        return language


class MemberRestrictionMiddleware:
    """Keep a frozen member from writing, and a hidden one from everything but their notice.

    Hidden is suspended, or leaving at the member's own request; a leaving member
    also reaches the page that calls it off. Every one of them reaches the copy of
    their data.

    This is the guard on the member's own requests; what runs in their name
    without a request (imports, the media-server hook, lists, push) stands down
    where it runs. It is placed after the message middleware, because a refusal
    says why.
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
