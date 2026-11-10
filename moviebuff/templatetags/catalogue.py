"""How templates name what the catalogue stores in TMDB's words."""

from django import template

from moviebuff.catalogue_language import genre_name

register = template.Library()


@register.filter
def genre(name: str) -> str:
    """A genre, as stored and matched, named in the reader's language."""
    return genre_name(name)
