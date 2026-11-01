from django.utils.functional import SimpleLazyObject

from .sections import may_enter


def moderation(request):
    """Tell the bar whether the reader has a page to open here, read only if it asks.

    Holding a capability whose page does not exist yet is not a way in: the link
    would lead to a refusal.
    """
    return {"MODERATION": SimpleLazyObject(lambda: may_enter(request.user))}
