"""How templates name what the catalogue stores in TMDB's words."""

from django import template

from moviebuff.catalogue_language import genre_name

register = template.Library()


@register.filter
def genre(name: str) -> str:
    return genre_name(name)
