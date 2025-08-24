from django.utils.html import escape

from .utils import absolute_url


def build_review_content(movie, watched):
    """Build HTML content for a review note."""
    url = absolute_url(f"/movies/details/{movie.id}")
    title = escape(movie.title)
    parts = []

    if watched.rating is not None:
        parts.append(f'rated <a href="{url}">{title}</a> {watched.rating}/5')
    else:
        parts.append(f'watched <a href="{url}">{title}</a>')

    if watched.review:
        parts.append(escape(watched.review))
    if watched.watched_date:
        parts.append(str(watched.watched_date.date()))

    parts.append(f'<a href="{url}">Read on MovieBuff</a>')
    return " ".join(parts)
