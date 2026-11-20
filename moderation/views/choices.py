"""What a list's address asks for, kept to the values the list knows.

An address is typed, shared and kept in bookmarks: whatever it carries that the
list does not know reads as the list's default, never as an error.
"""

OLDEST = "oldest"
NEWEST = "newest"
QUEUE_ORDERS = (OLDEST, NEWEST)


def one_of(request, name: str, allowed, default: str = "") -> str:
    """Return the ``name`` the address asks for if it is one of ``allowed``, else ``default``."""
    value = request.GET.get(name, default)
    return value if value in allowed else default


def newest_first(request, default: str) -> tuple[str, bool]:
    """Return the order a queue is read in, and whether that is newest first."""
    order = one_of(request, "sort", QUEUE_ORDERS, default)
    return order, order == NEWEST
