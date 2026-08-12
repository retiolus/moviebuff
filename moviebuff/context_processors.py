from django.utils.functional import SimpleLazyObject

from .navigation import items_for


def navigation(request):
    """Expose the primary navigation to every template that draws the bar.

    Most renders are not a page: every scroll of a list comes back through here
    to return a handful of rows, and none of those rows contains the bar. So the
    work of resolving it — a reverse per entry, and the reader's own name — is
    left undone until a template actually asks for it.
    """
    return {"PRIMARY_NAV": SimpleLazyObject(lambda: items_for(request))}
