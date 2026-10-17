"""The lists block a film or series page carries, without that app importing this one."""

from django import template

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
