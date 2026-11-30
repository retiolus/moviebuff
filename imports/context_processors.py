from django.utils.functional import SimpleLazyObject

from .selectors import open_import


def open_import_of(request):
    """Give every page the member's import waiting on them, read only where a template asks."""
    return {
        "OPEN_IMPORT": SimpleLazyObject(
            lambda: open_import(request.user) if request.user.is_authenticated else None
        )
    }
