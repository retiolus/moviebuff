from django.utils.functional import SimpleLazyObject

from .navigation import items_for
from .version import REPOSITORY, running_version


def navigation(request):
    """Expose the primary navigation to every template that draws the bar.

    Most renders are not a page: every scroll of a list comes back through here
    to return a handful of rows, and none of those rows contains the bar. So the
    work of resolving it — a reverse per entry, and the reader's own name — is
    left undone until a template actually asks for it.
    """
    return {"PRIMARY_NAV": SimpleLazyObject(lambda: items_for(request))}


def csp_nonce(request):
    """Hand templates the nonce their inline scripts and styles need to run.

    Named as Django 6.0's own context processor names it, so that moving to the
    framework's policy changes settings and not templates.
    """
    return {"csp_nonce": getattr(request, "csp_nonce", "")}


def version(request):
    """Say which code serves the page, and where it can be read, at the foot of every page."""
    return {"MOVIEBUFF_VERSION": running_version(), "MOVIEBUFF_SOURCE": REPOSITORY}
