"""A member's words drawn with their links, mentions and hashtags opening pages here."""

from django import template
from django.utils.safestring import SafeString, mark_safe

from fedi.services.markup import links_here, shown

register = template.Library()


@register.filter
def words(text, holder=None) -> SafeString:
    """Draw ``text`` as its author wrote it, linking the accounts its note names.

    ``holder`` is the card or row drawing it: ``handle`` says whose server, ``mentioned`` who.
    """

    def field(name):
        return holder.get(name) if isinstance(holder, dict) else getattr(holder, name, None)

    handle = field("handle") or (field("author") or {}).get("handle")
    _, _, host = (handle if isinstance(handle, str) else "").lstrip("@").partition("@")
    mentioned = field("mentioned") or frozenset()
    return shown(text if isinstance(text, str) else "", author_host=host, mentioned=mentioned)


@register.filter
def pages_here(html, reply=None) -> SafeString:
    """Point the account and hashtag links of an answer's sanitised markup at pages here."""
    note = reply.get("raw") if isinstance(reply, dict) else getattr(reply, "raw", None)
    tags = note.get("tag") if isinstance(note, dict) else None
    return mark_safe(links_here(html or "", tags))
