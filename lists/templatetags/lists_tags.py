"""What templates draw of lists: the block a film or series page carries, without that
app importing this one, and what members wrote, folded as peers fold it."""

from django import template
from django.utils.safestring import SafeString

from fedi.spoilers import folded_marks
from lists.selectors import lists_holding

register = template.Library()


@register.inclusion_tag("lists/components/on_lists.html", takes_context=True)
def lists_card(context, work, kind):
    """Draw the way onto a list for ``work``, and the reader's lists already holding it.

    ``kind`` is ``"movie"`` or ``"show"``, the word the list pages take in their
    addresses.
    """
    user = context["request"].user
    return {
        "work": work,
        "kind": kind,
        "holding": lists_holding(work, user) if user.is_authenticated else [],
        "csrf_token": context.get("csrf_token"),
    }


@register.filter
def folded(text: str) -> SafeString:
    """Escape what a member wrote on a list, folding it where NeoDB's marks fold it.

    As every peer reading the list folds it: the same words hide the same ending here.
    """
    return folded_marks(text)
