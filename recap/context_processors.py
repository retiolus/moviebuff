from django.utils import timezone
from django.utils.functional import SimpleLazyObject

from .selectors import banner, recap_years


def _about_the_recap(request) -> bool:
    """Whether the page is one the banner leads to: the year tab, or the recap's own page."""
    match = request.resolver_match
    name = match.url_name if match else ""
    return name == "recap_manage" or (name == "actor" and request.GET.get("tab") == "year")


def recap_banner(request):
    """``RECAP_BANNER``: the year whose recap is ready and a few of its posters, or ``None``;
    ``RECAP_YEARS``: the years the member has a recap of.

    Read only if a page asks; outside December and January the banner costs nothing.
    """
    return {
        "RECAP_BANNER": SimpleLazyObject(
            lambda: (
                None if _about_the_recap(request) else banner(request.user, timezone.localdate())
            )
        ),
        "RECAP_YEARS": SimpleLazyObject(lambda: recap_years(request.user)),
    }
