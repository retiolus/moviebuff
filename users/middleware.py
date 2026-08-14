"""Language selection for members who have stored one."""

from django.conf import settings
from django.utils import translation

from users.models import UserProfile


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
        user = getattr(request, "user", None)
        if user is None or not user.is_authenticated:
            return ""
        # Read the column rather than the profile: this runs on every
        # authenticated request, and nothing else here needs the row.
        language = (
            UserProfile.objects.filter(user=user)
            .values_list("language", flat=True)
            .first()
        )
        if not language:
            return ""
        # A language dropped from settings.LANGUAGES leaves the rows that chose it
        # behind. Serving it anyway would mean serving a catalogue this server no
        # longer ships.
        if language not in dict(settings.LANGUAGES):
            return ""
        return language
