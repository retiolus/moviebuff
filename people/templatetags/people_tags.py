"""What templates draw of people: a title's credits, without that app importing this one."""

from django import template

from people.crafts import job_label
from people.selectors import credits_of

register = template.Library()


@register.simple_tag
def subject_credits(subject):
    """Return the credits of a film, a series, a season or an episode, laid out for its page."""
    return credits_of(subject)


@register.filter
def job(credit) -> str:
    """Name a credit's job in the reader's language, or in TMDB's word when it has none here."""
    return job_label(credit.job)
