"""Reading members back, for the pages that list them."""

from __future__ import annotations

from django.contrib.auth import get_user_model
from django.db.models import Q

# How short a search can be before it stops naming anyone in particular: two
# letters match half the members of a server.
NAME_MIN_LENGTH = 3


def members_named(words, *, limit=3) -> list:
    """Return the members whose handle or name holds these words, for a title search.

    Offered unasked, beside the titles a search found, so it is stricter than
    the ``@`` search a reader chooses: only accounts that are active and that
    let themselves be found (``fedi_discoverable``).
    """
    words = " ".join((words or "").split())
    if len(words) < NAME_MIN_LENGTH:
        return []
    return list(
        get_user_model()
        .objects.filter(is_active=True, userprofile__fedi_discoverable=True)
        .filter(Q(username__icontains=words) | Q(userprofile__display_name__icontains=words))
        .select_related("userprofile")
        .order_by("username")[:limit]
    )
