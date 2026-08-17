"""Where an action sends the reader once it is done.

Marking something watched used to happen in one place — the title's own page —
and landing back on it was the only sensible answer. It happens from a card in
a feed now too, and a reader who ticked something off while scrolling wants to
carry on scrolling, not to be put on a page they did not ask for. Where the
action came from is the only thing that knows which of the two it was.

The address is the caller's to type, so it is checked against this site before
anybody is sent to it: an unvalidated ``next`` is an open redirect with a
friendly name on it.
"""

from django.utils.encoding import iri_to_uri
from django.utils.http import url_has_allowed_host_and_scheme


def back_to(request, fallback: str) -> str:
    """Return the page the caller asked to come back to, or ``fallback``."""
    asked = request.POST.get("next") or request.GET.get("next") or ""
    if asked and url_has_allowed_host_and_scheme(
        asked,
        allowed_hosts={request.get_host()},
        require_https=request.is_secure(),
    ):
        return iri_to_uri(asked)
    return fallback
