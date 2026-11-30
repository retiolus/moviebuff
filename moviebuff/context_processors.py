from django.utils.functional import SimpleLazyObject

from fedi.selectors import moviebuff_hosts

from .navigation import items_for
from .version import running_version, source_url


def navigation(request):
    """Expose the primary navigation to every template that draws the bar.

    Resolved lazily: most renders are list fragments with no bar.
    """
    return {"PRIMARY_NAV": SimpleLazyObject(lambda: items_for(request))}


def peers(request):
    """Name the servers known to run MovieBuff, for the stand-in picture of accounts elsewhere."""
    return {"MOVIEBUFF_HOSTS": SimpleLazyObject(moviebuff_hosts)}


def csp_nonce(request):
    """Hand templates the nonce their inline scripts and styles need to run.

    Named as Django 6.0's own context processor, so adopting it changes settings, not templates.
    """
    return {"csp_nonce": getattr(request, "csp_nonce", "")}


def version(request):
    return {"MOVIEBUFF_VERSION": running_version(), "MOVIEBUFF_SOURCE": source_url()}
