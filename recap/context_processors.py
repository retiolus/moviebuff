from django.utils import timezone
from django.utils.functional import SimpleLazyObject

from .selectors import banner, recap_years


def recap_banner(request):
    """``RECAP_BANNER``: the year whose recap is ready and a few of its posters, or ``None``;
    ``RECAP_YEARS``: the years the member has a recap of.

    Read only if a page asks; outside December and January the banner costs nothing.
    """
    return {
        "RECAP_BANNER": SimpleLazyObject(lambda: banner(request.user, timezone.localdate())),
        "RECAP_YEARS": SimpleLazyObject(lambda: recap_years(request.user)),
    }
