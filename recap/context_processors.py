from django.utils import timezone
from django.utils.functional import SimpleLazyObject

from .selectors import banner


def recap_banner(request):
    """``RECAP_BANNER``: the year whose recap the reader is told is ready and a few
    of its posters, or ``None``.

    Read only if a page asks; outside January it costs nothing.
    """
    return {"RECAP_BANNER": SimpleLazyObject(lambda: banner(request.user, timezone.localdate()))}
