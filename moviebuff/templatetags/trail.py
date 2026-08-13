"""The ancestors of a page, assembled where the page itself is written.

Where a page sits is one of the few things a template knows better than the
view behind it: the form for logging a film is under that film, and the view
serving the form has no reason to care. What a template cannot do on its own is
build a list, which is why every trail on this site used to stop after a single
ancestor — an episode called itself the child of a season, and nothing on the
page said which show that season belonged to.

    {% load trail %}
    {% crumbs show.get_absolute_url show.title season_url season_label as ancestors %}
    {% include 'moviebuff/components/breadcrumb.html' with crumbs=ancestors current=here %}

Pairs are read left to right, the root first. A pair missing either half is
dropped rather than drawn as a gap or as a step that cannot be walked: a note
about a title this server does not hold has nowhere local to point, and saying
so with an empty crumb would be worse than not saying it.
"""

from django import template
from django.template import TemplateSyntaxError

register = template.Library()


@register.simple_tag
def crumbs(*pairs):
    """Return ``url, label`` arguments as the list of ancestors of a page."""
    if len(pairs) % 2:
        raise TemplateSyntaxError("crumbs takes a url and a label for each ancestor")
    return [
        {"url": url, "label": label}
        for url, label in zip(pairs[::2], pairs[1::2], strict=True)
        if url and label
    ]
