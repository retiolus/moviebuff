from django.utils.functional import SimpleLazyObject

from .unplaced import titles_waiting_for


def to_sort(request):
    """Give every page how many titles a member's servers sent that wait on them.

    ``TO_SORT`` is read only where a template asks — the account menu and the
    Connections tab — so a render that draws neither costs nothing.
    """
    return {
        "TO_SORT": SimpleLazyObject(
            lambda: titles_waiting_for(request.user) if request.user.is_authenticated else 0
        )
    }
